"""Metaclass for DotEnvConfig field discovery."""

from __future__ import annotations

import ast
import builtins
import copy
import inspect
import sys
import types
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import (
    Annotated,
    Any,
    ClassVar,
    Final,
    ForwardRef,
    Literal,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
)
from uuid import UUID

from dotenvmodel._casefold import casefold_collision, plain_str_members
from dotenvmodel._redaction import redact_url_password
from dotenvmodel._typing import is_optional_type, resolve_type_aliases, unwrap_optional
from dotenvmodel.caching import _normalize_ttl
from dotenvmodel.coercion import (
    DisjointLiteralUnion,
    InvalidLiteralUnionError,
    _declared_type_name,
    _is_empty_tuple_annotation,
    _is_unusable_json,
    contains_path_type,
    declared_disjoint_union,
    flatten_literal_union,
    is_non_finite_capable_type,
    is_string_like_type,
    resolve_literal_union,
)
from dotenvmodel.exceptions import TypeAliasResolutionError
from dotenvmodel.fields import (
    _MISSING,
    _VALIDATOR_SPECS_ATTR,
    FieldInfo,
    _bound_family,
    _format_bound,
    _hook_bind,
    _RequiredSentinel,
    _ValidatorHook,
    _ValidatorSpec,
)
from dotenvmodel.types import (
    _NOT_JSON,
    _SECRET_PLACEHOLDER,
    SecretStr,
    _json_inner_type,
    contains_sensitive_type,
)

# A pydantic validator decorator left in a class namespace is a silently inert
# hook: DotEnvConfig only honours its own field pipeline. A pydantic decorator
# proxy carries ``decorator_info`` whose ``decorator_repr`` names the
# decorator. Detection is duck-typed because pydantic is not a dependency.
# Only the two validators are rejected; other pydantic decorators
# (@computed_field, @field_serializer, @model_serializer) are also silently
# inert here and are deliberately not guarded.
_PYDANTIC_VALIDATOR_REPRS: Final[dict[str, str]] = {
    "@model_validator": "@pydantic.model_validator",
    "@field_validator": "@pydantic.field_validator",
}


def _pydantic_validator_decorator(value: object) -> str | None:
    """Display name of the pydantic validator decorator on a namespace value.

    Plain and ``staticmethod``/``classmethod``-wrapped values are inspected.
    Returns ``None`` for every other value: pydantic *data* objects,
    non-validator pydantic decorators, and ordinary class-body attributes.
    """
    target: object = value
    if isinstance(target, (staticmethod, classmethod)):
        target = target.__func__
    info = getattr(target, "decorator_info", None)
    if info is None:
        return None
    decorator_repr = getattr(info, "decorator_repr", None)
    if not isinstance(decorator_repr, str):
        return None
    return _PYDANTIC_VALIDATOR_REPRS.get(decorator_repr)


def _reject_pydantic_validators(namespace: dict[str, Any]) -> None:
    """Fail class definition when a pydantic validator would silently no-op.

    Raises:
        TypeError: If any namespace value is a pydantic validator decorator.
    """
    for value in namespace.values():
        decorator = _pydantic_validator_decorator(value)
        if decorator is not None:
            raise TypeError(
                f"{decorator} is not supported on DotEnvConfig; "
                "use post_load() for model-wide validation or "
                "dotenvmodel.field_validator for field hooks."
            )


def _apply_optional_default(field_info: FieldInfo, field_type: Any) -> None:
    """Default an Optional field with no explicit default, factory, or required marker to ``None``."""
    if (
        field_info.default is _MISSING
        and field_info.default_factory is None
        and not field_info._explicit_required
        and is_optional_type(field_type)
    ):
        field_info.default = None
        field_info.required = False


def _restore_shadowed_annotation(
    annotation: Any,
    field_name: str,
    assigned: Any,
    *,
    _nested: bool = False,
    _preserve_ellipsis: bool = False,
    _restore_assigned: bool = False,
) -> Any:
    """Replace an assigned field value captured where its type was intended.

    Python evaluates an annotated assignment's annotation with the assigned
    value already in the class namespace: ``int: list[int] = Field()`` can
    therefore record ``list[FieldInfo(...)]``. Replace that identical value
    with the field name so normal hint resolution sees the builtin or outer
    type instead. Complete annotations matching their defaults (for example
    ``value: type = type``), ``None`` and ``...`` (``value: None = None``,
    ``pair: tuple[str, ...] = ...``), and user data inside Literal/Annotated
    metadata must remain unchanged.
    """
    if annotation is assigned:
        if assigned is ... and _preserve_ellipsis:
            # tuple and Callable use Ellipsis as syntax in fixed positions.
            return annotation
        if _restore_assigned and (assigned is None or assigned is ... or isinstance(assigned, str)):
            return field_name
        if assigned is None and not _nested:
            # A complete None annotation is a real type, not a placeholder.
            return annotation
        if assigned is ... and not _nested:
            # A complete Ellipsis annotation is the required-field spelling.
            return annotation
        annotation_name = (
            assigned if isinstance(assigned, str) else getattr(assigned, "__name__", None)
        )
        if annotation_name is None or annotation_name == field_name:
            return field_name
        return annotation

    if isinstance(annotation, list):
        items = [
            _restore_shadowed_annotation(
                item,
                field_name,
                assigned,
                _nested=True,
                _restore_assigned=_restore_assigned,
            )
            for item in annotation
        ]
        if all(new is old for new, old in zip(items, annotation, strict=True)):
            return annotation
        return items

    origin = get_origin(annotation)
    if origin is Literal:
        return annotation
    args = get_args(annotation)
    if not args:
        return annotation

    if origin is Annotated:
        resolved = _restore_shadowed_annotation(
            args[0],
            field_name,
            assigned,
            _nested=True,
            _restore_assigned=_restore_assigned,
        )
        if resolved is args[0]:
            return annotation
        return Annotated[(resolved, *args[1:])]

    resolved_args = tuple(
        _restore_shadowed_annotation(
            arg,
            field_name,
            assigned,
            _nested=True,
            _preserve_ellipsis=(
                (origin is tuple and index == 1) or (origin == Callable and index == 0)
            ),
            _restore_assigned=_restore_assigned,
        )
        for index, arg in enumerate(args)
    )
    if all(new is old for new, old in zip(resolved_args, args, strict=True)):
        return annotation
    if origin is types.UnionType or origin is Union:
        return Union[resolved_args]  # noqa: UP007  # Dynamic alias reconstruction.
    return origin[resolved_args]


# Annotations that configure field processing for the whole class instead of
# defining fields. They are skipped by field discovery and keep their value as
# ordinary class attributes, readable by `load()` and inherited by subclasses.
_BOOL_CLASS_SETTINGS = (
    "strip_strings",
    "url_unquote_secrets",
    "interpolate_values",
    "allow_non_finite",
)
# The class-level settings declaring a closed set of strings, with the values
# each accepts. A typo ("forbide") would otherwise fall through to an
# unintended branch — the strictest one, for extra_policy.
# Must match the Literal[...] declarations on DotEnvConfig.
_STRING_CLASS_SETTINGS: Final[Mapping[str, tuple[str, ...]]] = {
    "extra_policy": ("ignore", "warn", "forbid"),
    "extra_policy_scope": ("all", "dotenv"),
}
_CLASS_SETTINGS = frozenset(
    (
        "env_prefix",
        "env_selector_var",
        "extra_ignored_vars",
        "extra_ignored_prefixes",
        "cached_ttl",
        *_STRING_CLASS_SETTINGS,
        *_BOOL_CLASS_SETTINGS,
    )
)
# The class-level allowlists the unknown-key scan consults. Both are validated
# by the same rules, so the declaration contract has one implementation.
_EXTRA_IGNORED_SETTINGS = ("extra_ignored_vars", "extra_ignored_prefixes")


def _is_field_declaration_value(value: object) -> bool:
    """True when *value* is a field marker rather than a plain class-setting value."""
    return isinstance(value, (FieldInfo, _RequiredSentinel)) or value is ...


def _reserved_class_setting_error(class_name: str, setting_name: str) -> TypeError:
    """Build the diagnostic for a field-shaped declaration of a reserved class setting."""
    return TypeError(
        f"{class_name}.{setting_name} is a reserved DotEnvConfig class setting and cannot be "
        f"declared as an environment-backed field; rename the field and pass "
        f"Field(alias={setting_name.upper()!r}) to read that environment variable, or assign "
        f"{setting_name} directly without Field()/Required/... to configure the class setting"
    )


def _render_allowed_values(allowed: tuple[str, ...]) -> str:
    """Render a closed set of accepted settings values for an error message."""
    quoted = [repr(value) for value in allowed]
    if len(quoted) <= 2:
        return " or ".join(quoted)
    return f"{', '.join(quoted[:-1])}, or {quoted[-1]}"


def _validate_extra_ignored_entries(setting_name: str, raw: object) -> None:
    """Validate an ``extra_ignored_vars``/``extra_ignored_prefixes`` declaration.

    Both allowlists feed exact, case-sensitive matching against environment
    variable names, so a coerced container or a partially validated entry would
    either silently drop an exemption the author meant to declare or exempt a
    name no environment variable can ever match. Both are rejected here, at
    class-definition time, regardless of the ``extra_policy`` in force; valid
    entries are never rewritten.

    Raises:
        TypeError: If *raw* is not a ``frozenset`` or holds a non-``str``.
        ValueError: If an entry is empty or whitespace-only.
    """
    if not isinstance(raw, frozenset):
        raise TypeError(
            f"{setting_name} must be a frozenset of str, got {type(raw).__name__}: {raw!r}"
        )
    for item in raw:
        if not isinstance(item, str):
            raise TypeError(
                f"{setting_name} entries must be str, got {type(item).__name__}: {item!r}"
            )
        if not item.strip():
            raise ValueError(f"{setting_name} entries must be non-empty strings, got {item!r}")


# The field types each bound family can constrain, phrased for a declaration
# error message.
_BOUND_FAMILY_FIELD_TYPES: Final[Mapping[str, str]] = {
    "numeric": "int, float, or Decimal",
    "timedelta": "timedelta",
    "datetime": "datetime",
    "date": "date",
}

# The exact numeric annotations `Field(multiple_of=...)` supports. Exact-type
# membership is deliberate: `bool` is an `int` subclass, and every custom
# numeric subclass is a different type, so neither can carry the exact
# divisibility check the loader implements.
_MULTIPLE_OF_SUPPORTED_SCALARS: Final[tuple[type[Any], ...]] = (int, float, Decimal)


def _reject_invalid_literal_unions(
    class_name: str,
    fields: Mapping[str, tuple[Any, FieldInfo]],
    own_fields: set[str],
) -> None:
    """Fail class definition for a ``Literal``-bearing union no load can honour.

    A ``Literal | Scalar`` union is loadable only when its arms share no
    external value: otherwise an environment string could silently become a
    sentinel or a scalar depending on declaration order. The verdict — allowed
    scalar families and members, runtime-value overlap, and external-spelling
    overlap — is the analysis the loader itself runs, so class definition and
    load cannot disagree. A union with no ``Literal`` arm keeps its existing
    tolerance and is reported at load time instead.

    Runs before every other field guard, so the annotations those guards see
    are known to be loadable in shape. An alias that cannot be expanded is
    skipped: class definition has no live type to judge and load reports the
    problem.

    Raises:
        TypeError: If a field declares a ``Literal`` union that cannot be
            resolved unambiguously. A sensitive declaration never renders its
            member values.
    """
    for field_name, (field_type, field_info) in fields.items():
        if field_name not in own_fields:
            continue
        try:
            resolved_type = resolve_type_aliases(field_type)
        except TypeAliasResolutionError:
            # Class definition tolerates an alias it cannot expand and load
            # reports the real problem; there is no live type to analyse.
            continue
        sensitive = field_info.sensitive or contains_sensitive_type(resolved_type)
        try:
            resolve_literal_union(resolved_type, sensitive=sensitive)
        except InvalidLiteralUnionError as exc:
            raise TypeError(
                f"{class_name}.{field_name} declares a Literal union that is not loadable: {exc}"
            ) from exc


def _is_multiple_of_capable_type(field_type: Any) -> bool:
    """True when an alias-resolved annotation can carry ``Field(multiple_of=...)``.

    The answer is exact on purpose. Only the built-in ``int``/``float``/
    ``Decimal`` types the loader produces can be divided exactly, so ``bool``
    (an ``int`` subclass, but never a quantity), an ``Enum``/``IntEnum``, a
    numeric ``Json[...]`` payload, a custom numeric subclass, and every
    temporal, collection, or nested-section annotation are rejected even where
    ``issubclass`` would call them numeric. A ``DisjointLiteralUnion`` follows
    its scalar arm: its ``Literal`` members are sentinels that never reach the
    runtime check. ``Optional[T]`` unwraps first, so it is checked as ``T``.
    """
    resolved = unwrap_optional(field_type)
    union = declared_disjoint_union(resolved)
    if union is not None:
        return union.scalar_type in _MULTIPLE_OF_SUPPORTED_SCALARS
    return resolved in _MULTIPLE_OF_SUPPORTED_SCALARS


def _reject_multiple_of_on_unsupported_types(
    class_name: str,
    fields: Mapping[str, tuple[Any, FieldInfo]],
    own_fields: set[str],
) -> None:
    """Fail class definition when ``Field(multiple_of=...)`` cannot apply.

    A divisibility check only means something for a numeric value, so declaring
    a step on any other annotation would load silently while constraining
    nothing. Runs after the union grammar guard, so the annotations inspected
    here are known to be loadable in shape, and again when a deferred PEP 695
    alias resolves at load time. Inherited fields were already checked against
    the annotation they were declared with.

    Raises:
        TypeError: If a field declares ``multiple_of`` on an annotation other
            than ``int``, ``float``, ``Decimal``, their ``Optional`` forms, or
            a disjoint ``Literal | Scalar`` union with one of those scalar
            arms.
    """
    for field_name, (field_type, field_info) in fields.items():
        if field_name not in own_fields or field_info.multiple_of is None:
            continue
        try:
            resolved_type = resolve_type_aliases(field_type)
        except TypeAliasResolutionError:
            # Class definition tolerates an alias it cannot expand and load
            # reports the real problem; there is no live type to judge.
            continue
        if _is_multiple_of_capable_type(resolved_type):
            continue
        rendered_type = _render_declared_type(field_type, resolved_type, field_info)
        raise TypeError(
            f"{class_name}.{field_name} declares multiple_of="
            f"{_format_bound(field_info.multiple_of)}, but its type {rendered_type} "
            "cannot carry an exact divisibility check; multiple_of applies only to "
            "int, float, Decimal, their Optional forms, and disjoint Literal unions "
            "with an int, float, or Decimal scalar arm"
        )


def _field_bound_family(field_type: Any) -> str | None:
    """The bound family an alias-resolved field annotation can carry.

    Optional forms unwrap first. Classification follows the runtime value
    families: numbers for `int`/`float`/`Decimal` (including `bool`, as Python
    classes it), timestamps for `datetime`, calendar dates for `date`, and
    durations for `timedelta`. Supported subclasses and wrappers keep their
    runtime family's bounds — an `IntEnum` field, an integer `Literal`, or a
    numeric scalar `Json[T]`, for example, is bounded numerically. `datetime`
    is checked before `date` because a timestamp is also a date; a type outside
    these families (`str`, a collection, a nested section) returns None. A
    ``DisjointLiteralUnion`` inherits the family of its scalar arm: its
    sentinels are not bounded values, and the values that arm loads are.
    """
    resolved = unwrap_optional(field_type)
    json_inner = _json_inner_type(resolved)
    if json_inner is not _NOT_JSON:
        # JSON decoding produces Python numeric values for a numeric declared
        # payload, and those values received numeric bounds before this check.
        # It never produces datetime/date/timedelta objects, so temporal bounds
        # remain invalid on Json annotations. A ``Literal | Scalar`` payload is
        # opaque to the disjoint-union grammar (coercion never analyses a JSON
        # payload), so its arms are not classified here: a bound accepted for
        # one arm would fail validation on the other.
        if json_inner is None or declared_disjoint_union(json_inner) is not None:
            return None
        return "numeric" if _field_bound_family(json_inner) == "numeric" else None
    union = declared_disjoint_union(resolved)
    if union is not None:
        return _field_bound_family(union.scalar_type)
    flattened = flatten_literal_union(resolved)
    if get_origin(resolved) is Literal or flattened is not None:
        # Literal members are runtime values, so classify them with the same
        # helper as declared bounds. This covers numeric members and temporal
        # Enum mixins without duplicating their subclass rules here. A bool is
        # a numeric field value even though it is not a meaningful bound.
        members = get_args(resolved) if flattened is None else flattened.literal_values
        families = {
            "numeric" if isinstance(member, bool) else _bound_family(member)
            for member in members
            if member is not None
        }
        return families.pop() if len(families) == 1 else None
    if not inspect.isclass(resolved):
        return None
    if issubclass(resolved, (int, float, Decimal)):
        return "numeric"
    if issubclass(resolved, timedelta):
        return "timedelta"
    if issubclass(resolved, datetime):
        return "datetime"
    if issubclass(resolved, date):
        return "date"
    return None


def _reject_mismatched_bound_families(
    class_name: str,
    fields: Mapping[str, tuple[Any, FieldInfo]],
    own_fields: set[str],
) -> None:
    """Fail class definition when a bound cannot constrain its field's type.

    A bound is only meaningful for the value family it was declared in, so a
    `timedelta` bound on an `int` field or a `date` bound on a `datetime` field
    would otherwise either raise a raw `TypeError` at load time or silently
    never apply. Both would only surface once the config was loaded, so the
    mismatch is rejected at class definition instead. Runs after forward
    references resolve, so the annotation checked is the live type `load()`
    uses. Fields are examined in declaration order.

    Raises:
        TypeError: If a field declares a bound from a family its type is not.
    """
    for field_name, (field_type, field_info) in fields.items():
        if field_name not in own_fields:
            # An inherited field was already checked against the annotation it
            # was declared with.
            continue
        family = field_info.bound_family
        if family is None:
            continue
        try:
            resolved_type = resolve_type_aliases(field_type)
            if _is_unusable_json(unwrap_optional(resolved_type)):
                # Loading owns the field-scoped diagnostic for an unresolvable
                # Json payload; do not replace it with a bound-family error.
                continue
            field_family = _field_bound_family(resolved_type)
        except TypeAliasResolutionError:
            # Class definition tolerates an alias it cannot expand, including
            # one in a Json payload, and load reports the real problem; there
            # is no live type to compare.
            continue
        if field_family == family:
            continue
        declared_bounds = ", ".join(
            f"{param_name}={_format_bound(bound)}"
            for param_name, bound in (
                ("ge", field_info.ge),
                ("le", field_info.le),
                ("gt", field_info.gt),
                ("lt", field_info.lt),
            )
            if bound is not None
        )
        rendered_type = _render_declared_type(field_type, resolved_type, field_info)
        raise TypeError(
            f"{class_name}.{field_name} declares {declared_bounds}, but its type "
            f"{rendered_type} cannot carry {family} bounds (which require "
            f"{_BOUND_FAMILY_FIELD_TYPES[family]} fields)"
        )


def _render_declared_type(field_type: Any, resolved_type: Any, field_info: FieldInfo) -> str:
    """Render a declaration error's field type without echoing authored values.

    ``Literal`` members are data the author wrote, and on a sensitive field
    they are secret like any other value. A typing form renders value-free, but
    a runtime generic such as ``Json[...]`` has no typing origin and reaches
    its parameters through ``str()``, so its members cannot be redacted one by
    one. A sensitive declaration is therefore masked as a whole — the same
    contract ``_reject_path_options_on_non_path_types`` already applies.
    """
    if field_info.sensitive or contains_sensitive_type(resolved_type):
        return "<sensitive>"
    return _declared_type_name(field_type)


def _is_enum_field(field_type: Any) -> bool:
    """True when the alias-resolved annotation is an ``Enum`` (or ``Optional`` of one).

    Enum members keep their identity and existing value/name matching, so a
    case-insensitive declaration cannot apply to the field itself. A
    ``Literal[...]`` that happens to contain an ``Enum`` member is not an Enum
    field: its plain-string members remain casefoldable alongside it.
    """
    unwrapped = unwrap_optional(field_type)
    return inspect.isclass(unwrapped) and issubclass(unwrapped, Enum)


def _casefoldable_members(field_type: Any, field_info: FieldInfo) -> tuple[str, ...]:
    """The declared spellings a case-insensitive match can select for a field.

    A plain ``str`` field takes its spellings from ``choices``; a
    ``Literal[...]`` field from its plain-string members (including mixed forms
    such as ``Literal[1, "auto"]``); a ``Literal``-bearing union — disjoint
    (``int | Literal["auto"]``) or flattened (``Literal["a"] | Literal["b"]``)
    — from the plain-string members of all its ``Literal`` arms. Every other
    annotation has nothing a casefolded match could return a canonical spelling
    for. The annotation is alias-resolved by the caller; ``Optional[...]`` is
    unwrapped here.
    """
    unwrapped = unwrap_optional(field_type)
    union = declared_disjoint_union(unwrapped)
    if union is not None:
        return plain_str_members(union.literal_values)
    flattened = flatten_literal_union(unwrapped)
    if flattened is not None:
        return plain_str_members(flattened.literal_values)
    if get_origin(unwrapped) is Literal:
        return plain_str_members(get_args(unwrapped))
    if unwrapped is str and field_info.choices is not None:
        return plain_str_members(field_info.choices)
    return ()


def _render_colliding_literal_member(member: str, *, sensitive: bool) -> str:
    """Render one member of a Literal casefold-collision error without leaking secrets."""
    if sensitive:
        return _SECRET_PLACEHOLDER
    return redact_url_password(member)


def _reject_unsupported_case_insensitive_fields(
    class_name: str,
    fields: Mapping[str, tuple[Any, FieldInfo]],
    own_fields: set[str],
) -> None:
    """Fail class definition when ``case_sensitive=False`` cannot apply to a field.

    Case-insensitive matching normalizes a plain-string input to one declared
    spelling, so the flag is only meaningful for a plain ``str`` field with
    ``choices`` or a ``Literal``-bearing field carrying at least one
    plain-string member. Declaring it on a sensitive type (``SecretStr``, a DSN,
    a collection holding either), on an ``Enum``, or on a field with no
    plain-string member to match would silently never apply, so the declaration
    fails at class definition instead. Runs after forward references resolve and
    PEP 695 aliases are expanded, so the annotation checked is the live type
    ``load()`` uses; inherited fields were already checked against the
    annotation they were declared with.

    ``choices`` collisions are rejected at ``Field()`` construction, where no
    annotation is available; ``Literal[...]`` collisions need the resolved
    annotation, so they are rejected here. Sensitive member values are
    redacted before they can reach the error text.

    A case-insensitive declaration is also the only way the two arms of a
    ``Literal | Scalar`` union can start colliding: casefolding widens the
    spellings the field accepts, so a sentinel can fold onto an ``Enum``
    member's value or name. The union analysis is re-run with the field's
    case-insensitive matching to reject that at class definition rather than
    leaving an ambiguous load.

    Raises:
        TypeError: If ``case_sensitive=False`` is declared where a
            case-insensitive match cannot apply, or where it makes the union's
            arms indistinguishable.
        ValueError: If two plain-string ``Literal`` members collide under
            ``str.casefold()``.
    """
    for field_name, (field_type, field_info) in fields.items():
        if field_name not in own_fields or field_info.case_sensitive:
            continue
        try:
            resolved_type = resolve_type_aliases(field_type)
        except TypeAliasResolutionError:
            # Class definition tolerates an alias it cannot expand and load
            # reports the real problem; there is no live type to judge.
            continue
        rendered_type = _render_declared_type(field_type, resolved_type, field_info)
        if contains_sensitive_type(resolved_type):
            raise TypeError(
                f"{class_name}.{field_name} declares case_sensitive=False, but its "
                "declared type is sensitive and always matches exactly; "
                "case-insensitive matching applies to plain str choices and Literal "
                "string members"
            )
        if _is_enum_field(resolved_type):
            raise TypeError(
                f"{class_name}.{field_name} declares case_sensitive=False, but its type "
                f"{rendered_type} is an Enum; Enum members keep their existing "
                "value/name matching and identity"
            )
        members = _casefoldable_members(resolved_type, field_info)
        if not members:
            raise TypeError(
                f"{class_name}.{field_name} declares case_sensitive=False, but its type "
                f"{rendered_type} has nothing to match case-insensitively; declare a "
                "plain str field with plain-string choices or a Literal with "
                "plain-string members"
            )
        colliding_members = casefold_collision(members)
        if colliding_members is not None:
            first, second = (
                _render_colliding_literal_member(member, sensitive=field_info.sensitive)
                for member in colliding_members
            )
            raise ValueError(
                f"{class_name}.{field_name} declares case_sensitive=False, but its "
                f"Literal members {first!r} and {second!r} have the same casefolded "
                "spelling"
            )
        union = declared_disjoint_union(resolved_type)
        if union is not None:
            sensitive = field_info.sensitive or contains_sensitive_type(resolved_type)
            try:
                resolve_literal_union(resolved_type, case_sensitive=False, sensitive=sensitive)
            except InvalidLiteralUnionError as exc:
                raise TypeError(
                    f"{class_name}.{field_name} declares case_sensitive=False, but {exc}"
                ) from exc


def _reject_finite_on_unsupported_types(
    class_name: str,
    fields: Mapping[str, tuple[Any, FieldInfo]],
    own_fields: set[str],
) -> None:
    """Fail class definition when explicit `Field(finite=...)` is declared on an unsupported type.

    Explicit per-field `Field(finite=True/False)` is limited to `float`,
    `Decimal`, their `Optional` forms, and disjoint literal unions with one of
    those scalar arms (after forward-reference and PEP 695 alias resolution).
    Other annotations — `int`, `str`, collections, `Json[T]`,
    temporal scalars, and nested sections — cannot carry an explicit `finite`
    override. Class-level `allow_non_finite = False` still validates any decoded
    `float`/`Decimal` root value at runtime (including a scalar root produced by
    `Json[T]`) without recursively walking JSON containers. Inherited fields
    were already checked against the annotation they were declared with.

    Raises:
        TypeError: If a field declares explicit `Field(finite=...)` on an
            annotation other than `float`, `Decimal`, their `Optional` forms,
            or a disjoint literal union with a `float`/`Decimal` scalar arm.
    """
    for field_name, (field_type, field_info) in fields.items():
        if field_name not in own_fields or field_info.finite is None:
            continue
        try:
            resolved_type = resolve_type_aliases(field_type)
        except TypeAliasResolutionError:
            # Class definition tolerates an alias it cannot expand and load
            # reports the real problem; there is no live type to judge.
            continue
        if is_non_finite_capable_type(field_type):
            continue
        rendered_type = _render_declared_type(field_type, resolved_type, field_info)
        raise TypeError(
            f"{class_name}.{field_name} declares finite={field_info.finite!r}, which is "
            f"not supported for type {rendered_type}; explicit Field(finite=...) applies "
            "only to float, Decimal, and their Optional forms, and to disjoint Literal "
            "unions with a float or Decimal scalar arm"
        )


def _is_delimited_collection_type(field_type: Any) -> bool:
    """True when a delimited collection annotation can drop blank items.

    The string coercion path splits a value on the separator only for ``list``
    and ``set`` (parameterized or not) and a variadic ``tuple[T, ...]``, which
    is exactly the set of annotations that produces blank items a repeated
    separator can leave behind. The bare builtin container classes carry no
    origin and never reach that path — ``typing.List`` and its siblings are the
    unparameterized spellings that do — while a fixed-length tuple keeps every
    declared position and ``frozenset`` is not supported for string coercion.
    """
    origin = get_origin(field_type)
    if origin is list or origin is set:
        return len(get_args(field_type)) <= 1
    if origin is tuple:
        args = get_args(field_type)
        if not args:
            return not _is_empty_tuple_annotation(field_type)
        return len(args) == 2 and args[1] is Ellipsis
    return False


def _reject_drop_empty_on_unsupported_types(
    class_name: str,
    fields: Mapping[str, tuple[Any, FieldInfo]],
    own_fields: set[str],
) -> None:
    """Fail class definition when ``Field(drop_empty=True)`` cannot apply.

    Only a string-delimited collection has blank items to drop, so an explicit
    ``drop_empty=True`` on any other annotation would load silently while
    filtering nothing. Rejecting the declaration keeps the option's contract
    and the values a load produces aligned, and the same guard runs again when
    a deferred PEP 695 alias resolves at load time. Inherited fields were
    already checked against the annotation they were declared with.

    Raises:
        TypeError: If a field declares ``drop_empty=True`` on an annotation
            other than ``list[T]``, ``set[T]``, ``tuple[T, ...]``, the
            unparameterized ``typing.List``/``typing.Set``/``typing.Tuple``,
            or their ``Optional`` forms.
    """
    for field_name, (field_type, field_info) in fields.items():
        if field_name not in own_fields or not field_info.drop_empty:
            continue
        try:
            resolved_type = resolve_type_aliases(field_type)
        except TypeAliasResolutionError:
            # Class definition tolerates an alias it cannot expand and load
            # reports the real problem; there is no live type to judge.
            continue
        if _is_delimited_collection_type(unwrap_optional(resolved_type)):
            continue
        rendered_type = _render_declared_type(field_type, resolved_type, field_info)
        raise TypeError(
            f"{class_name}.{field_name} declares drop_empty=True, but its type "
            f"{rendered_type} does not parse delimited items; drop_empty applies only "
            "to list[T], set[T], tuple[T, ...], and unparameterized "
            "typing.List/typing.Set/typing.Tuple (including their Optional forms)"
        )


def _is_reject_blank_capable_type(resolved_type: Any) -> bool:
    """True when an alias-resolved annotation matches ``Field(reject_blank=True)``'s exact-type contract.

    The contract intentionally restricts ``reject_blank=True`` to exact ``str``
    and ``SecretStr`` annotations (unwrapping ``Optional`` first). A ``str``
    subclass (a DSN type, a custom string type, ``StrEnum``), a ``Literal``
    member, a disjoint union arm, and every collection or non-string scalar are
    rejected even where ``issubclass`` would treat them as string-like.
    """
    resolved = unwrap_optional(resolved_type)
    return resolved is str or resolved is SecretStr


def _reject_reject_blank_on_unsupported_types(
    class_name: str,
    fields: Mapping[str, tuple[Any, FieldInfo]],
    own_fields: set[str],
) -> None:
    """Fail class definition when ``Field(reject_blank=True)`` is declared on an unsupported annotation.

    ``reject_blank=True`` follows an exact-annotation contract limited to
    ``str``, ``SecretStr``, and their ``Optional`` forms (after alias
    expansion), so declaring it on any other annotation fails immediately
    rather than applying outside that contract or silently doing nothing. Runs
    after the union grammar guard, so the annotations inspected here are known
    to be loadable in shape, and again when a deferred PEP 695 alias resolves
    at load time. ``reject_blank=False`` stays legal everywhere because it only
    restates the default. Inherited fields were already checked against the
    annotation they were declared with.

    Raises:
        TypeError: If a field declares ``reject_blank=True`` on a resolvable
            annotation other than ``str``, ``SecretStr``, their ``Optional``
            forms, or aliases resolving to them.
    """
    for field_name, (field_type, field_info) in fields.items():
        if field_name not in own_fields or not field_info.reject_blank:
            continue
        try:
            resolved_type = resolve_type_aliases(field_type)
        except TypeAliasResolutionError:
            # Class definition tolerates an alias it cannot expand and load
            # reports the real problem; there is no live type to judge.
            continue
        if _is_reject_blank_capable_type(resolved_type):
            continue
        rendered_type = _render_declared_type(field_type, resolved_type, field_info)
        raise TypeError(
            f"{class_name}.{field_name} declares reject_blank=True, which is "
            f"not supported for type {rendered_type}; reject_blank applies only to str, "
            "SecretStr, and their Optional forms"
        )


def _reject_path_options_on_non_path_types(
    class_name: str,
    fields: Mapping[str, tuple[Any, FieldInfo]],
    own_fields: set[str],
) -> None:
    """Fail class definition when a Path-only option cannot apply.

    ``require_file``, ``require_dir``, and ``resolve_relative_to="env_dir"``
    all describe a ``Path`` value, so declaring one on an annotation with no
    reachable ``Path`` would check or anchor nothing and silently load. The
    declaration fails at class definition instead, using the same predicate
    the loader uses to decide which annotations it finalizes. Runs after
    forward references resolve, so the annotation checked is the live type
    ``load()`` uses; inherited fields were already checked against the
    annotation they were declared with. Legacy ``resolve_path`` stays
    declaration-compatible on every type. ``require_exists`` remains compatible
    with ordinary non-Path annotations, but the disjoint-union guard below
    rejects it where neither arm can carry a Path check.

    Raises:
        TypeError: If a field declares one of those options on an annotation
            without a supported, reachable ``Path``.
    """
    for field_name, (field_type, field_info) in fields.items():
        if field_name not in own_fields:
            continue
        anchored = field_info.resolve_relative_to != "cwd"
        if not (field_info.require_file or field_info.require_dir or anchored):
            continue
        try:
            resolved_type = resolve_type_aliases(field_type)
        except TypeAliasResolutionError:
            # Class definition tolerates an alias it cannot expand and load
            # reports the real problem; there is no live type to judge.
            continue
        if contains_path_type(resolved_type):
            continue
        declared = ", ".join(
            [
                f"{option}={value!r}"
                for option, value in (
                    ("require_file", field_info.require_file),
                    ("require_dir", field_info.require_dir),
                )
                if value
            ]
            + ([f"resolve_relative_to={field_info.resolve_relative_to!r}"] if anchored else [])
        )
        # An annotation can carry Literal values, including through a runtime
        # Json[...] class name. Never stringify one on a sensitive field: those
        # values are declaration data, but they are still secrets to redact.
        rendered_type = _render_declared_type(field_type, resolved_type, field_info)
        raise TypeError(
            f"{class_name}.{field_name} declares {declared}, but its type "
            f"{rendered_type} is not a supported Path-containing annotation; "
            "these options apply only to Path, Optional[Path], and collections of Path"
        )


# The string constraints whose meaning depends on the value being a string.
_STRING_CONSTRAINT_OPTIONS: Final[tuple[str, ...]] = (
    "min_length",
    "max_length",
    "regex",
    "starts_with",
    "ends_with",
)


def _render_declared_option(value: object, field_info: FieldInfo) -> str:
    """Render a declared string option value, masked on a sensitive field.

    A sensitive field's declared string options (a ``starts_with`` prefix, an
    ``ends_with`` suffix, a ``regex``) are authored data as secret as the
    values the field loads, so no declaration diagnostic echoes them. Numeric
    options stay readable, because they carry no authored text.
    """
    if field_info.sensitive and isinstance(value, str):
        return _SECRET_PLACEHOLDER
    return repr(value)


def _literal_union_constraint_conflicts(
    union: DisjointLiteralUnion, field_info: FieldInfo
) -> list[tuple[str, str]]:
    """The declared constraints *union* cannot carry, as ``(declaration, reason)``.

    A disjoint union loads two kinds of value: a declared sentinel, and a value
    from the scalar arm. Runtime validation skips scalar-only checks on a
    sentinel, so only a constraint that describes the scalar arm's shape
    constrains the values that arm loads. Everything listed here describes a
    shape neither arm has: a string constraint on a non-string arm governs
    neither the sentinels nor the scalar values, while a collection size, a UUID
    version on another scalar, and ``require_exists`` likewise apply to neither.

    A declaration carries the constraint's declared value, so each option is
    rendered through ``_render_declared_option`` and a sensitive field never
    reports the text it declared.
    """
    scalar_type = union.scalar_type
    conflicts: list[tuple[str, str]] = []
    if not is_string_like_type(scalar_type):
        for option in _STRING_CONSTRAINT_OPTIONS:
            value = getattr(field_info, option)
            if value is not None:
                conflicts.append(
                    (
                        f"{option}={_render_declared_option(value, field_info)}",
                        "string constraints apply only to a str-like scalar arm",
                    )
                )
    for option in ("min_items", "max_items"):
        value = getattr(field_info, option)
        if value is not None:
            conflicts.append(
                (
                    f"{option}={value}",
                    "collection constraints apply only to collection fields",
                )
            )
    if field_info.uuid_version is not None and scalar_type is not UUID:
        conflicts.append(
            (
                f"uuid_version={field_info.uuid_version}",
                "uuid_version applies only to a UUID scalar arm",
            )
        )
    if field_info.require_exists:
        conflicts.append(("require_exists=True", "require_exists applies only to Path fields"))
    return conflicts


def _reject_incompatible_literal_union_constraints(
    class_name: str,
    fields: Mapping[str, tuple[Any, FieldInfo]],
    own_fields: set[str],
) -> None:
    """Fail class definition when a constraint cannot apply to a union's arms.

    A ``Literal | Scalar`` field holds either a declared sentinel or a value
    from the scalar arm, and runtime validation skips scalar-only checks on a
    sentinel by design. A constraint describing a shape neither arm has
    therefore cannot govern the values the field holds: a string constraint on
    a non-string arm governs neither sentinels nor scalar values, while a
    collection size, a UUID version on a non-UUID arm, and ``require_exists``
    would never apply at all. Rejecting the declaration at class definition
    keeps the constraint contract and the loaded values aligned.

    Bounds and ``finite`` are handled by their own guards, which already follow
    the scalar arm. Inherited fields were checked against the annotation they
    were declared with; an alias that cannot be expanded is left to load.

    Raises:
        TypeError: If a field declares a string, collection, ``uuid_version``,
            or ``require_exists`` constraint its union's arms cannot carry.
    """
    for field_name, (field_type, field_info) in fields.items():
        if field_name not in own_fields:
            continue
        try:
            resolved_type = resolve_type_aliases(field_type)
        except TypeAliasResolutionError:
            # Class definition tolerates an alias it cannot expand and load
            # reports the real problem; there is no live type to judge.
            continue
        union = declared_disjoint_union(resolved_type)
        if union is None:
            continue
        conflicts = _literal_union_constraint_conflicts(union, field_info)
        if not conflicts:
            continue
        declaration, reason = conflicts[0]
        raise TypeError(
            f"{class_name}.{field_name} declares {declaration}, but its type "
            f"{_render_declared_type(field_type, resolved_type, field_info)} is a "
            f"disjoint Literal union whose {_declared_type_name(union.scalar_type)} arm "
            f"cannot carry it; {reason}"
        )


# Every declaration guard, in the order they must run: the union grammar first,
# so the annotations the option guards see are known to be loadable in shape.
# Class definition and the load path's deferred-declaration check run this same
# sequence, so the two can never disagree about what a declaration may hold.
_DECLARATION_GUARDS: Final[
    tuple[Callable[[str, Mapping[str, tuple[Any, FieldInfo]], set[str]], None], ...]
] = (
    _reject_invalid_literal_unions,
    _reject_multiple_of_on_unsupported_types,
    _reject_mismatched_bound_families,
    _reject_finite_on_unsupported_types,
    _reject_drop_empty_on_unsupported_types,
    _reject_unsupported_case_insensitive_fields,
    _reject_path_options_on_non_path_types,
    _reject_incompatible_literal_union_constraints,
    _reject_reject_blank_on_unsupported_types,
)


def _deferred_declaration_fields(
    fields: Mapping[str, tuple[Any, FieldInfo]],
    own_fields: set[str],
) -> frozenset[str]:
    """The own fields whose declaration class definition could not check yet.

    Every guard above skips an annotation whose type aliases cannot be
    expanded. A PEP 695 alias evaluates its body on first access, so an alias
    whose names are not bound yet at class creation is tolerated: there is no
    live type to judge. The load path later resolves that alias for real, which
    is why the names are recorded here — `_reject_deferred_declaration()` runs
    the same guards then instead of loading a declaration nothing validated.

    Args:
        fields: The class's assembled field map.
        own_fields: Names declared by this class, not inherited.

    Returns:
        The names of this class's own fields whose annotation raises
        `TypeAliasResolutionError` now.
    """
    deferred: set[str] = set()
    for field_name in own_fields:
        try:
            resolve_type_aliases(fields[field_name][0])
        except TypeAliasResolutionError:
            deferred.add(field_name)
    return frozenset(deferred)


def _reject_deferred_declaration(
    class_name: str,
    field_name: str,
    field_type: Any,
    field_info: FieldInfo,
) -> None:
    """Run every declaration guard for one field whose alias resolved late.

    Class definition owns the guards, but it can only check an annotation whose
    aliases expand at that moment. Once the load path expands a deferred alias,
    the declaration can be judged — and must be, or a constraint, bound,
    ``finite`` override, case-insensitive matching, or Path option that class
    definition rejects on a direct annotation would silently never apply. The
    call reuses the guard functions themselves, in their established order, over
    a one-field field map, so both entry points share one definition of a valid
    declaration.

    Args:
        class_name: The declaring class's name, for the guards' diagnostics.
        field_name: The field being checked; it is treated as this class's own
            field, which is what a deferred declaration is.
        field_type: The declared annotation; each guard expands it now that the
            load path could expand it.
        field_info: The *declared* field metadata, not a policy-resolved
            snapshot: an unset ``finite`` must stay `None` so the guard only
            rejects an explicit override.

    Raises:
        TypeError: If a guard rejects the declaration.
        ValueError: If two ``Literal`` members collide under ``casefold()``.
    """
    fields = {field_name: (field_type, field_info)}
    own_fields = {field_name}
    for guard in _DECLARATION_GUARDS:
        guard(class_name, fields, own_fields)


def _get_annotations_from_namespace(
    namespace: dict[str, Any],
    module_globals: dict[str, Any],
    localns: dict[str, Any],
) -> dict[str, Any]:
    """Extract annotations from a class namespace dict.

    On Python 3.14+ (PEP 649/749), annotations are lazily evaluated and
    __annotations__ is not in the namespace during metaclass __new__.
    Instead, an __annotate_func__ is present and must be called to get the
    annotation values. `Format.FORWARDREF` reports an unresolvable name as a
    forward reference instead of raising, so hint resolution decides its fate
    once per field.
    """
    if "__annotations__" in namespace:
        return namespace["__annotations__"]

    if sys.version_info >= (3, 14):
        import annotationlib

        annotate_func = annotationlib.get_annotate_from_class_namespace(namespace)
        if annotate_func is not None:
            # A lazy annotation closes over the class dictionary, where an
            # assigned field can shadow a type in its own or a later field's
            # annotation (``int: list[int]``). Remove only actual fields while
            # evaluating: ClassVar constants, private names, and class settings
            # remain available as values in annotations such as Literal[NAME].
            annotation_names = annotationlib.call_annotate_function(
                annotate_func, annotationlib.Format.STRING
            )
            assigned_names = [
                field_name
                for field_name, annotation in annotation_names.items()
                if field_name in namespace
                and not field_name.startswith("_")
                and field_name not in _CLASS_SETTINGS
                and not _is_classvar_annotation(annotation, module_globals, namespace, localns)
            ]
            assigned = {name: namespace.pop(name) for name in assigned_names}
            try:
                return annotationlib.call_annotate_function(
                    annotate_func, annotationlib.Format.FORWARDREF
                )
            finally:
                namespace.update(assigned)

    return {}


def _module_globals(namespace: dict[str, Any]) -> dict[str, Any]:
    """The defining module's globals, used as `get_type_hints` globalns."""
    module_name = namespace.get("__module__")
    if not isinstance(module_name, str):
        return {}
    module = sys.modules.get(module_name)
    return vars(module) if module is not None else {}


def _defining_frame_locals(namespace: dict[str, Any]) -> dict[str, Any]:
    """Snapshot the enclosing function's locals for a locally-defined class.

    Annotations on a class defined inside a function may name types that only
    exist in that function's scope (a nested config, a local Enum). Capturing
    the defining frame's locals gives hint resolution the same scope the
    annotation was written in. Module-level classes return `{}` without
    touching frames, and the snapshot is never stored on the class or logged.
    """
    qualname = namespace.get("__qualname__")
    module_name = namespace.get("__module__")
    if not isinstance(qualname, str) or ".<locals>." not in qualname:
        return {}
    if not isinstance(module_name, str):
        return {}

    frame = inspect.currentframe()
    try:
        frame = frame.f_back if frame is not None else None
        while frame is not None:
            # Skip this module's own frames (the metaclass machinery) so the
            # snapshot comes from the frame that defined the class.
            if frame.f_globals.get("__name__") == module_name and module_name != __name__:
                return dict(frame.f_locals)
            frame = frame.f_back
    finally:
        del frame
    return {}


_NOT_FOUND: Final = object()
_BROKEN_HEAD: Final = object()


def _resolve_head(node: ast.expr, namespaces: tuple[dict[str, Any], ...]) -> object:
    """Resolve a qualifier (``CV``, ``typing.ClassVar``) against live namespaces.

    Only the qualifier chain is looked up; a subscript's type arguments are
    never evaluated. Returns `_NOT_FOUND` when no namespace defines the base
    name and `_BROKEN_HEAD` when the base name resolves but the attribute does
    not, so a qualified spelling is only treated as absent when the whole head
    is absent.
    """
    attributes: list[str] = []
    cursor: ast.expr = node
    while isinstance(cursor, ast.Attribute):
        attributes.append(cursor.attr)
        cursor = cursor.value
    if not isinstance(cursor, ast.Name):
        return _NOT_FOUND

    for namespace in namespaces:
        if cursor.id not in namespace:
            continue
        value: object = namespace[cursor.id]
        for attribute in reversed(attributes):
            value = getattr(value, attribute, _BROKEN_HEAD)
            if value is _BROKEN_HEAD:
                return _BROKEN_HEAD
        return value
    return _NOT_FOUND


def _head_name(node: ast.expr) -> str | None:
    """The final identifier of a qualifier: ``CV`` or ``typing.ClassVar``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _first_subscript_arg(node: ast.Subscript) -> ast.expr:
    """The first type argument of a subscript expression."""
    if isinstance(node.slice, ast.Tuple) and node.slice.elts:
        return node.slice.elts[0]
    return node.slice


def _is_textual_wrapper(node: ast.expr, namespaces: tuple[dict[str, Any], ...]) -> bool:
    """Whether *node* names ``Annotated`` or ``Final``, resolved when possible."""
    resolved = _resolve_head(node, namespaces)
    if resolved is not _NOT_FOUND:
        return resolved is Annotated or resolved is Final
    # Imported only under TYPE_CHECKING: the textual name is all we have, and
    # skipping a nested ClassVar is still the safe reading.
    return _head_name(node) in ("Annotated", "Final")


def _parse_expression(source: str) -> ast.expr | None:
    try:
        return ast.parse(source.strip(), mode="eval").body
    except SyntaxError:
        return None


def _is_string_classvar(
    annotation: str,
    namespaces: tuple[dict[str, Any], ...],
) -> bool:
    """Whether a string annotation declares a `ClassVar`."""
    node = _parse_expression(annotation)
    while node is not None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            # PEP 563 stores an explicitly quoted annotation as a string
            # constant, including when it is nested inside Annotated/Final.
            node = _parse_expression(node.value)
        elif isinstance(node, ast.Subscript) and _is_textual_wrapper(node.value, namespaces):
            node = _first_subscript_arg(node)
        else:
            break
    if node is None:
        return False
    head = node.value if isinstance(node, ast.Subscript) else node
    resolved = _resolve_head(head, namespaces)
    if resolved is not _NOT_FOUND:
        return resolved is ClassVar
    return _head_name(head) == "ClassVar"


def _is_classvar_annotation(
    annotation: object,
    module_globals: dict[str, Any],
    namespace: dict[str, Any],
    localns: dict[str, Any],
) -> bool:
    """Whether *annotation* declares a `ClassVar` rather than a config field.

    Handles the runtime forms (`ClassVar`, `ClassVar[T]`, outer `Annotated`
    and `Final` wrappers), `ForwardRef`, and PEP 563 string annotations,
    including qualified, aliased, and quoted spellings. The qualifier is
    resolved against the class body, the defining function's locals, and the
    module globals, so a runtime alias is recognised while a user-defined
    `ClassVar` class is not. Inner subscript types are never evaluated, so
    `ClassVar[UndefinedType]` is skipped without a lookup.

    Args:
        annotation: The declared annotation value from the class body.
        module_globals: The defining module's globals.
        namespace: The class namespace being created.
        localns: Snapshot of the defining function's locals, or `{}`.
    """
    namespaces = (namespace, localns, module_globals)
    if isinstance(annotation, str):
        return _is_string_classvar(annotation, namespaces)
    if isinstance(annotation, ForwardRef):
        return _is_string_classvar(annotation.__forward_arg__, namespaces)

    candidate = annotation
    while True:
        origin = get_origin(candidate)
        if origin is not Annotated and origin is not Final:
            break
        candidate = get_args(candidate)[0]
    if isinstance(candidate, str):
        return _is_string_classvar(candidate, namespaces)
    if isinstance(candidate, ForwardRef):
        return _is_string_classvar(candidate.__forward_arg__, namespaces)
    return candidate is ClassVar or get_origin(candidate) is ClassVar


def _needs_hint_resolution(annotation: object) -> bool:
    """Whether *annotation* still contains an unresolved name.

    Recurses into generic arguments so a `list[ForwardRef(...)]` produced by
    Python 3.14+ forward-reference annotations is resolved rather than left
    half-evaluated. `Annotated` metadata and `Literal` values are user data, not
    annotations, so only `Annotated`'s first argument is inspected.
    """
    if isinstance(annotation, (str, ForwardRef)):
        return True
    if isinstance(annotation, list):
        # Callable stores its parameter types in a list inside get_args().
        return any(_needs_hint_resolution(arg) for arg in annotation)
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Annotated:
        # Only the first argument is a type annotation; metadata entries are
        # arbitrary user data, not forward references.
        return bool(args) and _needs_hint_resolution(args[0])
    if origin is Literal:
        return False
    return any(_needs_hint_resolution(arg) for arg in args)


def _resolve_own_field_hints(
    cls: ConfigMeta,
    own_fields: set[str],
    module_globals: dict[str, Any],
    localns: dict[str, Any],
) -> None:
    """Resolve forward references in this class's own field annotations.

    Each unresolved field resolves against a one-field holder class, so a
    failure is attributed to the field that caused it rather than collapsing
    the whole class's annotations. Fields explicitly marked with `Field(...)`,
    `Required`, or a bare ellipsis carry `_explicit_required=True` and keep
    that required declaration instead of gaining an implicit `None` default
    when their resolved annotation is Optional.
    Class-body names (nested classes, Enums,
    aliases) are in scope; this class's own field names are not, because
    their class attributes are placeholders and a field named after a builtin
    (``int: int``) must not shadow the builtin. An inherited field is never
    re-resolved: the class that declared it already resolved or rejected it.

    Raises:
        TypeError: If a field annotation names a type that is unavailable at
            runtime, chained to the original resolution error.
    """
    unresolved = [
        field_name
        for field_name in cls._fields
        if field_name in own_fields and _needs_hint_resolution(cls._fields[field_name][0])
    ]
    if not unresolved:
        return

    class_names = {name: value for name, value in vars(cls).items() if name not in own_fields}
    effective_localns = {**localns, **class_names}
    for field_name in unresolved:
        annotation = cls._fields[field_name][0]
        holder = type(
            "_FieldHintHolder",
            (),
            {
                "__module__": cls.__module__,
                "__annotations__": {field_name: annotation},
                "__type_params__": getattr(cls, "__type_params__", ()),
            },
        )
        field_info = cls._fields[field_name][1]
        try:
            hints = get_type_hints(holder, globalns=module_globals, localns=effective_localns)
        except (NameError, AttributeError, SyntaxError, TypeError) as exc:
            rendered_annotation = "<sensitive>" if field_info.sensitive else repr(annotation)
            raise TypeError(
                f"cannot resolve annotation {rendered_annotation} for {cls.__name__}.{field_name}; "
                "ensure the type is importable at runtime rather than only under "
                "TYPE_CHECKING"
            ) from exc
        resolved = hints[field_name]
        _apply_optional_default(field_info, resolved)
        cls._fields[field_name] = (resolved, field_info)


# Attributes through which a wrapper object can hold the function a
# @field_validator marker was placed on. The supported forms expose the
# marker directly; these wrappers hide it where collection never looks.
_HIDDEN_MARKER_ATTRS = ("fget", "func", "__wrapped__")


def _reject_hidden_validator_marker(class_name: str, attr_name: str, value: Any) -> None:
    """Fail class definition when a namespace value hides a validator marker.

    Supported hook forms (plain function, staticmethod, classmethod) expose
    the ``@field_validator`` marker where collection looks for it. Wrapping
    the decorated function in a ``@property``, ``@cached_property``, or a
    similar descriptor hides the marker on ``fget``/``func``/``__wrapped__``
    — collection would silently wire nothing, letting a hook (e.g. one
    rejecting weak secrets) disappear without any error.

    Raises:
        TypeError: If a marker is reachable only through a wrapper.
    """
    for probe in _HIDDEN_MARKER_ATTRS:
        inner = getattr(value, probe, None)
        if inner is None:
            continue
        if getattr(inner, _VALIDATOR_SPECS_ATTR, None):
            raise TypeError(
                f"@field_validator hook {class_name}.{attr_name} is wrapped in "
                f"{type(value).__name__}, which hides it from the metaclass; "
                "attach @field_validator to a plain method, staticmethod, or "
                "classmethod instead (a module-level function assigned in "
                "the class body also works)"
            )


def _collect_validator_hooks(
    class_name: str,
    namespace: dict[str, Any],
) -> list[tuple[str, _ValidatorSpec, _ValidatorHook]]:
    """Find `@field_validator`-decorated callables in a class namespace.

    Returns one entry per (attribute, registration) pair in class-body
    definition order, so hooks attach in the order they were written.
    staticmethod and classmethod wrappers are unwrapped to the underlying
    function, where the decorator places its marker — whichever order the
    two decorators were applied in. A marker hidden inside another wrapper
    (a property, say) is rejected instead of silently wiring nothing.

    Args:
        class_name: Name of the class being created, for error messages
        namespace: The class-body namespace being turned into a class

    Returns:
        Collected (attribute name, spec, hook) entries, in definition order
    """
    collected: list[tuple[str, _ValidatorSpec, _ValidatorHook]] = []
    for attr_name, value in namespace.items():
        func: Any = value
        if isinstance(value, (staticmethod, classmethod)):
            func = value.__func__
        specs = getattr(func, _VALIDATOR_SPECS_ATTR, None)
        if not specs:
            _reject_hidden_validator_marker(class_name, attr_name, value)
            continue
        bind = _hook_bind(func)
        for spec in specs:
            collected.append((attr_name, spec, _ValidatorHook(attr_name, func, bind)))
    return collected


def _clone_field_info(info: FieldInfo) -> FieldInfo:
    """Copy a FieldInfo so hook wiring in a subclass never mutates the parent's.

    The shallow copy shares immutable metadata (defaults, compiled regex,
    the inline validator); the hook lists are replaced with fresh lists so
    editing the subclass's hooks cannot touch the parent class's entries.
    """
    clone = copy.copy(info)
    clone.before_validators = list(info.before_validators)
    clone.after_validators = list(info.after_validators)
    return clone


def _wire_validator_hooks(
    class_name: str,
    namespace: dict[str, Any],
    fields: dict[str, tuple[Any, FieldInfo]],
    own_fields: set[str],
) -> None:
    """Attach `@field_validator` hooks from a class namespace onto their fields.

    A registration naming a field that does not exist (after inheritance and
    this class's own annotations are assembled) fails here, at class
    definition time. Inherited hooks survive unless the subclass defines any
    same-named attribute: decorated again, the new method's hook replaces
    the inherited one; undecorated, the hook is removed. FieldInfo objects
    shared with a base class are copied before mutation, so the parent's
    wiring is never affected.

    Args:
        class_name: Name of the class being created, for error messages
        namespace: The class-body namespace being turned into a class
        fields: The assembled field map (inherited plus this class's own)
        own_fields: Field names whose FieldInfo was created in this class
            body (safe to mutate in place; the rest are shared with a base)
    """
    collected = _collect_validator_hooks(class_name, namespace)

    for attr_name, spec, _hook in collected:
        if spec.field_name not in fields:
            known = ", ".join(fields) or "(none)"
            raise ValueError(
                f'@field_validator("{spec.field_name}") on {class_name}.{attr_name} '
                f"does not match any field; known fields: {known}"
            )

    inherited_hooks = any(
        info.before_validators or info.after_validators for _, info in fields.values()
    )
    if not collected and not inherited_hooks:
        return

    shadowed = set(namespace)
    for field_name, (field_type, field_info) in fields.items():
        kept_before = [h for h in field_info.before_validators if h.method_name not in shadowed]
        kept_after = [h for h in field_info.after_validators if h.method_name not in shadowed]
        new_before = [
            hook
            for _attr, spec, hook in collected
            if spec.field_name == field_name and spec.mode == "before"
        ]
        new_after = [
            hook
            for _attr, spec, hook in collected
            if spec.field_name == field_name and spec.mode == "after"
        ]
        if (
            not new_before
            and not new_after
            and len(kept_before) == len(field_info.before_validators)
            and len(kept_after) == len(field_info.after_validators)
        ):
            continue
        if field_name not in own_fields:
            field_info = _clone_field_info(field_info)
            fields[field_name] = (field_type, field_info)
        field_info.before_validators = kept_before + new_before
        field_info.after_validators = kept_after + new_after


class ConfigMeta(type):
    """Metaclass that discovers field definitions on DotEnvConfig subclasses.

    Collects type annotations, associates them with FieldInfo metadata,
    inherits fields from parent classes, skips `ClassVar` class state, handles
    Optional defaults, resolves forward-reference annotations once per
    field, failing class creation when a field's type is unavailable at
    runtime, rejects a `Literal | Scalar` union the loader cannot resolve
    unambiguously, and rejects a declared constraint — a `ge`/`le`/`gt`/`lt`
    bound, `finite`, `case_sensitive=False`, a Path option, or a value-shape
    constraint — that the field's resolved type cannot carry.
    """

    # Declared here so classes using this metaclass expose these attributes to
    # type checkers. _fields is installed per class in __new__; env_prefix,
    # env_selector_var, and cached_ttl come from DotEnvConfig or an override.
    _fields: dict[str, tuple[Any, FieldInfo]]
    _deferred_declaration_fields: frozenset[str]
    env_prefix: ClassVar[str]
    env_selector_var: ClassVar[str | None]
    cached_ttl: ClassVar[float | timedelta | None]

    def __new__(mcs, name: str, bases: tuple[type, ...], namespace: dict[str, Any]) -> type:
        fields: dict[str, tuple[Any, FieldInfo]] = {}
        for base in bases:
            if hasattr(base, "_fields"):
                base_fields = cast("dict[str, tuple[Any, FieldInfo]]", base._fields)
                fields.update(base_fields)

        # A pydantic validator decorator in the class body would never run;
        # fail fast instead of silently dropping a validation hook.
        _reject_pydantic_validators(namespace)

        module_globals = _module_globals(namespace)
        localns = _defining_frame_locals(namespace)
        hints = _get_annotations_from_namespace(namespace, module_globals, localns)
        own_fields: set[str] = set()

        for field_name, field_type in hints.items():
            if field_name in namespace:
                field_type = _restore_shadowed_annotation(
                    field_type,
                    field_name,
                    namespace[field_name],
                    _restore_assigned=(
                        hasattr(builtins, field_name)
                        or any(
                            field_name in scope
                            and (
                                inspect.isclass(scope[field_name])
                                or get_origin(scope[field_name]) is not None
                            )
                            for scope in (localns, module_globals)
                        )
                    ),
                )
            if field_name.startswith("_"):
                continue
            # Class-level settings, not fields. Reject unambiguous field-shaped
            # declarations (annotation-only without ClassVar, or Field()/Required/...)
            # instead of silently dropping the field or emitting a cryptic value error.
            if field_name in _CLASS_SETTINGS:
                if field_name not in namespace:
                    if not _is_classvar_annotation(field_type, module_globals, namespace, localns):
                        raise _reserved_class_setting_error(name, field_name)
                elif _is_field_declaration_value(namespace[field_name]):
                    raise _reserved_class_setting_error(name, field_name)
                continue
            # ClassVar declares class state, not an environment-backed field.
            # A subclass redeclaring an inherited field as ClassVar removes it.
            if _is_classvar_annotation(field_type, module_globals, namespace, localns):
                fields.pop(field_name, None)
                continue

            field_value = namespace.get(field_name, _MISSING)

            if isinstance(field_value, FieldInfo):
                field_info = field_value
                _apply_optional_default(field_info, field_type)
            elif isinstance(field_value, _RequiredSentinel):
                field_info = FieldInfo(...)
            elif field_value is _MISSING:
                if is_optional_type(field_type):
                    field_info = FieldInfo(default=None)
                else:
                    field_info = FieldInfo()
            elif field_value is ...:
                field_info = FieldInfo(...)
            else:
                field_info = FieldInfo(default=field_value)

            # Decorator hooks are attached to the field NAME on the class, so
            # they survive a subclass redeclaring the field with a fresh
            # Field(...) (whose own parameters reset per redeclaration).
            prior = fields.get(field_name)
            if prior is not None:
                field_info.before_validators = list(prior[1].before_validators)
                field_info.after_validators = list(prior[1].after_validators)

            fields[field_name] = (field_type, field_info)
            own_fields.add(field_name)
            # Set to None instead of removing so __annotate__ can still resolve
            # the name on Python 3.14+ (PEP 649). FieldInfo objects must not
            # remain as class attributes since they'd be shared across instances.
            if field_name in namespace:
                namespace[field_name] = None

        # Reject unannotated field markers assigned to reserved class settings
        # (for example ``cached_ttl = Field()`` or ``env_prefix = Required``).
        for attr_name, attr_value in namespace.items():
            if attr_name in _CLASS_SETTINGS and _is_field_declaration_value(attr_value):
                raise _reserved_class_setting_error(name, attr_name)

        # Attach @field_validator hooks from this class body. Runs after the
        # field map is assembled so a hook may target an inherited field;
        # unknown names fail here, at class definition time.
        _wire_validator_hooks(name, namespace, fields, own_fields)

        namespace["_fields"] = fields
        cls = cast("ConfigMeta", super().__new__(mcs, name, bases, namespace))

        # Reject field markers inherited through a plain mixin before the
        # per-setting validators turn them into generic type errors.
        for setting in sorted(_CLASS_SETTINGS):
            if _is_field_declaration_value(getattr(cls, setting, None)):
                raise _reserved_class_setting_error(cls.__name__, setting)

        # Validate effective class-level settings after MRO assembly. A plain
        # mixin's value is inherited without passing through ConfigMeta itself,
        # so checking only this class's namespace would bypass every declaration
        # contract. env_prefix may be "" (unprefixed) or any string prefix; a
        # non-str value would either silently bind an unprefixed namespace or
        # break downstream string composition.
        prefix: object = cls.env_prefix
        if not isinstance(prefix, str):
            raise TypeError(f"env_prefix must be a str, got {type(prefix).__name__}")

        # The selector is either absent/None (no selector) or the name of a
        # process environment variable; an empty name would silently disable
        # the tier.
        selector = cls.env_selector_var
        if selector is not None and (not isinstance(selector, str) or not selector):
            raise TypeError(
                f"env_selector_var must be None or a non-empty str, got "
                f"{type(selector).__name__}: {selector!r}"
            )

        # Exemptions remain declaration contracts even under the default
        # "ignore" policy: a malformed one must not sit dormant until someone
        # enables the scan.
        for setting in _EXTRA_IGNORED_SETTINGS:
            _validate_extra_ignored_entries(setting, getattr(cls, setting))

        for setting in _BOOL_CLASS_SETTINGS:
            value = getattr(cls, setting)
            if not isinstance(value, bool):
                raise TypeError(f"{setting} must be a bool, got {type(value).__name__}: {value!r}")

        for setting, allowed in _STRING_CLASS_SETTINGS.items():
            value = getattr(cls, setting)
            # `isinstance` first: an unhashable or non-str value must fail with
            # this clean TypeError rather than an incidental comparison error.
            if not isinstance(value, str) or value not in allowed:
                raise TypeError(
                    f"{setting} must be {_render_allowed_values(allowed)}, got "
                    f"{type(value).__name__}: {value!r}"
                )

        # The TTL may be declared on a plain mixin, so the effective value is
        # validated rather than this class's namespace alone — the same rule
        # every class-level setting above follows. The caching module
        # re-validates under its lock before each population, because the
        # setting is ordinary class state that a later assignment can change.
        _normalize_ttl(cls.cached_ttl, name=f"{cls.__name__}.cached_ttl")

        _resolve_own_field_hints(cls, own_fields, module_globals, localns)
        # Record what cannot be judged yet before the guards silently skip it,
        # so the load path can run the same guards on the resolved annotation.
        # Inherited names ride along: a subclass load must check a declaration
        # its base could not.
        cls._deferred_declaration_fields = _deferred_declaration_fields(fields, own_fields).union(
            *(getattr(base, "_deferred_declaration_fields", frozenset()) for base in bases)
        )
        for guard in _DECLARATION_GUARDS:
            guard(name, fields, own_fields)

        return cls
