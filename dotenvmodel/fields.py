"""Field descriptor and Required sentinel for dotenvmodel."""

import copy
import inspect
import math
import operator
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from types import MappingProxyType
from typing import Any, Literal, TypeVar
from uuid import UUID

from dotenvmodel._casefold import casefold_collision_indices
from dotenvmodel.types import BaseDsn, SecretStr, _format_timedelta_iso8601

# Type variable for generic field types
T = TypeVar("T")

# Type of a callable decorated by @field_validator, preserved as-is
_F = TypeVar("_F", bound=Callable[..., Any])


class _MissingSentinel:
    """Sentinel to indicate a required field with no default."""

    def __repr__(self) -> str:
        return "..."


_MISSING = _MissingSentinel()


class _RequiredSentinel:
    """Sentinel to indicate a required field (explicit alternative to no default)."""

    def __repr__(self) -> str:
        return "Required"


# Public sentinel value for required fields
# Type checkers will see this as Any to avoid type errors
Required: Any = _RequiredSentinel()
"""Sentinel value marking a field as required.

Use this as a class attribute value instead of `Field(...)` when you want
to be explicit that a field is required. Functionally identical to
`Field(...)` (and to `Field()` on non-`Optional` fields; on `Optional[T]`
annotations, `Required`, `Field(...)`, and bare `...` keep the field
required, whereas `Field()` defaults to `None`).

When to use:
    - When you prefer the explicit `Required` syntax over `Field()`
    - For readability when a field has no constraints or defaults

Example:
    ```python
    class Config(DotEnvConfig):
        database_url: str = Required
        api_key: str = Required
        debug: bool = Field(default=False)  # Optional
    ```

See Also:
    - [`Field`][dotenvmodel.fields.Field]: For fields with defaults or constraints.
"""


@dataclass(frozen=True)
class ValidatorContext:
    """Context passed to a field's custom ``validator`` hook.

    When to use:
        - Received as the second argument of any ``Field(validator=...)``
          callable; you never construct it yourself

    Attributes:
        field_name: The Python field name (e.g. ``"api_key"``)
        env_var_name: The env var name that supplied the value, including any
            ``env_prefix`` or the matched ``alias`` (e.g. ``"APP_API_KEY"`` or
            the fallback alias that was present)

    Example:
        ```python
        def check_env_key(value: str, ctx: ValidatorContext) -> str:
            if not value.startswith("sk-"):
                raise ValueError(f"{ctx.env_var_name} must start with 'sk-'")
            return value

        class Config(DotEnvConfig):
            api_key: str = Field(validator=check_env_key)
        ```

    See Also:
        - [`Field`][dotenvmodel.fields.Field]: For attaching a validator to a field.
    """

    field_name: str
    env_var_name: str


def normalize_aliases(alias: str | Sequence[str] | None) -> tuple[str, ...]:
    """Return the ordered, immutable env-var alias tuple a declaration names.

    The single validator and snapshot for `Field(alias=...)` and
    `get_env_var_names()`: both accept the same argument and must agree on
    what it means. A single string is one alias; an ordered sequence is an
    ordered fallback list. The legacy empty string `alias=""` keeps its
    meaning as "no alias" and yields an empty tuple, so an existing
    unaliased field is unaffected.

    Args:
        alias: A single env var name, an ordered sequence of names, or None.

    Returns:
        The declared aliases in priority order, as an immutable tuple. Empty
        when no alias was declared.

    Raises:
        TypeError: If *alias* is not a `str`, an ordered sequence of `str`,
            or None. `bytes`/`bytearray` and unordered sets are rejected
            explicitly, as is a non-`str` sequence entry.
        ValueError: If a sequence is empty, an entry is blank, or a name is
            repeated — each is a declaration mistake that would otherwise
            make lookup order or error attribution ambiguous.
    """
    if alias is None:
        return ()
    if isinstance(alias, str):
        # Preserve the legacy scalar spelling: "" is no alias, anything else
        # (including whitespace) is used verbatim as an absolute name.
        return (alias,) if alias else ()
    if isinstance(alias, (bytes, bytearray)):
        raise TypeError(
            f"alias must be str, an ordered sequence of str, or None, got {type(alias).__name__}"
        )
    if isinstance(alias, (set, frozenset)):
        raise TypeError(
            "alias must be an ordered sequence of str (a list or tuple), not an "
            f"unordered {type(alias).__name__}; declaration order is the fallback priority"
        )
    if not isinstance(alias, Sequence):
        raise TypeError(
            f"alias must be str, an ordered sequence of str, or None, got {type(alias).__name__}"
        )
    names = tuple(alias)
    if not names:
        raise ValueError("alias sequence must not be empty; omit alias or pass at least one name")
    seen: set[str] = set()
    for name in names:
        if not isinstance(name, str):
            raise TypeError(f"alias entries must be str, got {type(name).__name__}: {name!r}")
        if not name.strip():
            raise ValueError(f"alias entries must be non-empty strings, got {name!r}")
        if name in seen:
            raise ValueError(f"alias names must be unique, got duplicate: {name!r}")
        seen.add(name)
    return names


def _validator_name(fn: Callable[..., Any]) -> str:
    """Return a display name for a validator callable.

    Falls back to the type name (e.g. ``"partial"`` for ``functools.partial``)
    so rendering is consistent across ``FieldInfo.__repr__`` and error paths.
    """
    return getattr(fn, "__name__", type(fn).__name__)


# Attribute the @field_validator decorator places on its target. The metaclass
# reads it from the class namespace to wire hooks onto fields.
_VALIDATOR_SPECS_ATTR = "__dotenvmodel_field_validator_specs__"


@dataclass(frozen=True)
class _ValidatorSpec:
    """One ``@field_validator`` registration placed on a callable."""

    field_name: str
    mode: Literal["before", "after"]


def field_validator(
    field_name: str, /, *, mode: Literal["before", "after"] = "after"
) -> Callable[[_F], _F]:
    """Register a method as a custom validation/transformation hook for one field.

    Apply inside a `DotEnvConfig` subclass; the metaclass attaches the
    decorated callable to the named field. The hook receives
    ``(value, ctx)`` — the same contract as `Field(validator=...)` — and its
    return value feeds the next pipeline stage.

    When to use:
        - When the validation logic is too long to sit inline in `Field(...)`
        - To attach several hooks to one field (stacking the decorator also
          registers one method for several fields)
        - To normalize the raw external string before built-in `strip` and
          type coercion (`mode="before"`)

    Supported callable forms (the receiver is detected from the first
    positional parameter name):
        - plain method: `def hook(self, value, ctx)` — bound to the instance
        - `@classmethod`: `def hook(cls, value, ctx)` — bound to the class
        - `@staticmethod` or module-level function: `def hook(value, ctx)` —
          no receiver; a module-level function is decorated at module level
          and assigned inside the class body

    Modes:
        - `mode="after"` (default): identical semantics to
          `Field(validator=...)` — runs on the coerced,
          built-in-constraint-validated value, may transform it (built-ins
          are not re-run), never runs on `None`, and runs even with
          `validate=False`. When both an inline `Field(validator=...)` and
          after-mode hooks exist, the inline hook runs first, then decorator
          hooks in definition order.
        - `mode="before"`: runs on the raw external value (the environment
            or `load_from_dict` string) before built-in `strip` and before
            type coercion, and may replace it — a `str` return re-enters the
            built-in strip and coercion, while a non-str return already
            typed as the field's declared type is accepted as-is (any other
            non-str return raises `TypeCoercionError`), then any declared
            Path options apply. Not applied to field defaults (defaults are
            author-controlled values, not
            external input needing normalization). Also runs with
            `validate=False`.

    Errors and secrets:
        A `ValueError`/`TypeError` raised by the hook is wrapped in
        `ConstraintViolationError` (`constraint="validator=<method name>"`)
        in either mode; other exceptions propagate unchanged. For sensitive
        fields (`SecretStr`, DSN types, collection types holding either, or
        `Field(sensitive=True)`) any failure is masked generically — including
        `mode="before"` hooks, which see the raw plaintext — so the secret
        cannot leak through the hook's error text. A hook that can produce a
        secret-free, actionable diagnostic opts in by raising an exact
        `ValidationError`/`ConstraintViolationError` with `safe_message=True`
        and `value=None`; only its `error_msg` is surfaced, on a freshly
        constructed error whose constraint and value are still replaced.

    Inheritance:
        Hooks are inherited. Redefining a same-named method in a subclass
        replaces that hook (redefining it without the decorator removes it);
        the parent class's hooks are never affected. Hooks survive a field
        being redeclared with a fresh `Field(...)`.

    Args:
        field_name: Name of the field the hook attaches to. The field must
            exist (on this class or a base) at class definition time, or
            class creation raises `ValueError`.
        mode: When the hook runs — `"before"` strip/coercion, or `"after"`
            coercion and built-in constraints (default).

    Raises:
        TypeError: If `field_name` is not a `str`, or the decorated target is
            not callable or does not support attribute assignment.
        ValueError: If `mode` is not `"before"` or `"after"`, or the named
            field does not exist on the class being defined.

    Example:
        ```python
        import logging

        from dotenvmodel import DotEnvConfig, Field, ValidatorContext, field_validator


        class AppConfig(DotEnvConfig):
            log_level: str = Field(default="ERROR", strip=True)

            @field_validator("log_level", mode="before")
            def uppercase_log_level(self, value: str, ctx: ValidatorContext) -> str:
                return value.upper()

            @field_validator("log_level")
            def convert_to_logging_int(self, value: str, ctx: ValidatorContext) -> int:
                return logging.getLevelNamesMapping().get(value, logging.ERROR)
        ```

    See Also:
        - [`Field`][dotenvmodel.fields.Field]: The inline single-hook form
          via `validator=`.
        - [`ValidatorContext`][dotenvmodel.fields.ValidatorContext]: The
          context argument every hook receives.
    """
    if not isinstance(field_name, str):
        raise TypeError(f"field_name must be str, got {type(field_name).__name__}")
    if mode not in ("before", "after"):
        raise ValueError(f"mode must be 'before' or 'after', got {mode!r}")
    spec = _ValidatorSpec(field_name=field_name, mode=mode)

    def decorator(fn: _F) -> _F:
        # The marker lives on the underlying function so the metaclass finds
        # it whichever order @field_validator and @staticmethod/@classmethod
        # were applied in. Callability is checked on the unwrapped target —
        # a bare classmethod object is not callable on every supported
        # Python version. The isinstance checks run against the Any-typed
        # alias so the decorated value's own type flows through unchanged.
        target: Any = fn
        if isinstance(target, (staticmethod, classmethod)):
            target = target.__func__
        if not callable(target):
            raise TypeError(f"@field_validator target must be callable, got {type(fn).__name__}")
        specs = getattr(target, _VALIDATOR_SPECS_ATTR, None)
        if specs is None:
            specs = []
            try:
                setattr(target, _VALIDATOR_SPECS_ATTR, specs)
            except AttributeError as e:
                raise TypeError(
                    "@field_validator target must support attribute assignment "
                    "(plain functions, methods, staticmethod/classmethod, and "
                    f"functools.partial do), got {type(fn).__name__}"
                ) from e
        specs.append(spec)
        return fn

    return decorator


def _hook_bind(func: Callable[..., Any]) -> Literal["instance", "class", "none"]:
    """Decide how a decorated hook callable receives its receiver.

    The first positional parameter's name is the convention: ``self`` binds
    the loading instance, ``cls`` binds the config class, and anything else
    — including callables with no inspectable signature — is called with
    just ``(value, ctx)``, the `@staticmethod`/module-function form.

    Args:
        func: The unwrapped callable the decorator marked

    Returns:
        The binding form for `DotEnvConfig` hook dispatch
    """
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError):
        return "none"
    positional = [
        param
        for param in signature.parameters.values()
        if param.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if not positional:
        return "none"
    first = positional[0].name
    if first == "self":
        return "instance"
    if first == "cls":
        return "class"
    return "none"


@dataclass(frozen=True)
class _ValidatorHook:
    """A `@field_validator` hook attached to a field, with its binding form.

    Instances are built by the metaclass and live on
    `FieldInfo.before_validators` / `FieldInfo.after_validators`.
    """

    method_name: str
    func: Callable[..., Any]
    bind: Literal["instance", "class", "none"]

    def resolve(self, instance: Any) -> Callable[[Any, ValidatorContext], Any]:
        """Return the hook as a plain ``(value, ctx) -> value`` callable.

        The receiver is bound per the detected form: the loading instance
        for ``self`` methods, the config class for ``cls`` methods, and
        nothing for static/module-function forms.
        """
        receiver: Any = None
        if self.bind == "instance":
            receiver = instance
        elif self.bind == "class":
            receiver = type(instance)
        return _BoundValidatorHook(self.func, receiver, self.method_name)


class _BoundValidatorHook:
    """Adapter calling a decorator-attached hook as ``(value, ctx) -> value``.

    Carries the method name as ``__name__`` so error rendering shows
    ``validator=<method name>``, exactly like the inline
    `Field(validator=...)` path.
    """

    def __init__(self, func: Callable[..., Any], receiver: Any, name: str) -> None:
        self._func = func
        self._receiver = receiver
        self.__name__ = name

    def __call__(self, value: Any, context: ValidatorContext) -> Any:
        if self._receiver is None:
            return self._func(value, context)
        return self._func(self._receiver, value, context)


# Immutable default types are handed out as-is: sharing them is safe.
# Membership is by EXACT type (pydantic's smart_deepcopy semantics) —
# subclasses of str/int/bytes/etc. can carry mutable state, so they fall
# through to copy.deepcopy. datetime subclasses date but is listed for
# clarity. Path instances (PosixPath/WindowsPath), DSN subclasses
# (HttpUrl, PostgresDsn, RedisDsn), and Enum members are not exact
# members; deepcopy handles them (enum singletons come back identical).
_IMMUTABLE_DEFAULT_TYPES: frozenset[type[Any]] = frozenset(
    {
        type(None),
        bool,
        int,
        float,
        complex,
        str,
        bytes,
        range,
        date,
        datetime,
        time,
        timedelta,
        Decimal,
        UUID,
        SecretStr,
        BaseDsn,
    }
)


def smart_deepcopy(value: Any, memo: dict[int, Any] | None = None) -> Any:
    """Return a value safe to hand out as a per-load default.

    Values whose exact type is immutable (``None``, ``bool``, ``int``,
    ``float``, ``complex``, ``str``, ``bytes``, ``range``, dates/times,
    ``timedelta``, ``Decimal``, ``UUID``, ``SecretStr``, ``BaseDsn``) are
    returned as-is at zero cost. Empty ``list``/``dict``/``set`` values get
    a shallow ``copy()`` — they hold nothing that could be shared.
    Everything else — non-empty or possibly nested containers, subclasses
    (which can carry mutable state), custom objects — is
    ``copy.deepcopy``-ed; singletons such as ``Enum`` members come back
    from ``deepcopy`` as the same object.

    This mirrors pydantic's ``smart_deepcopy`` (exact-type membership) so
    that a literal mutable default such as ``Field(default=["localhost"])``
    is isolated per ``load()`` call instead of being shared — and mutated —
    across every instance.

    Args:
        value: The literal default value to copy.
        memo: Optional deepcopy memo mapping ``id(obj)`` to its copy so
            callers walking cyclic graphs can share cycle tracking with
            ``copy.deepcopy``.

    Returns:
        The same object for exact-type immutable values, otherwise an
        independent copy.
    """
    if type(value) in _IMMUTABLE_DEFAULT_TYPES:
        return value
    if type(value) in (list, dict, set) and not value:
        return value.copy()
    return copy.deepcopy(value, memo)


def _copy_declarative_value(value: Any, memo: dict[int, Any]) -> Any:
    """Copy a declaration value's built-in container structure for isolation.

    Introspection snapshots must not share mutable built-in containers with the
    class declaration, while arbitrary user values stay opaque: a lock, module,
    custom object, or callable is shared by reference and its copy protocols
    (``__deepcopy__``, ``__copy__``, ``__reduce__``) are never invoked. Exact
    built-in containers are copied cycle-safely through *memo*: ``list``,
    ``dict`` values, ``set`` elements, ``bytearray``, ``tuple`` elements, and a
    ``MappingProxyType`` over a fresh copied ``dict``. Every other value, from
    exact immutable scalars to subclasses and opaque objects, is returned
    unchanged.

    Args:
        value: The declared value to copy.
        memo: Maps ``id`` of an already-copied container to its copy so cycles
            and shared references inside one snapshot stay consistent.

    Returns:
        An independent copy of built-in container structure, or *value* itself.
    """
    value_type = type(value)
    if value_type not in (
        list,
        dict,
        set,
        bytearray,
        tuple,
        MappingProxyType,
    ):
        return value
    if id(value) in memo:
        return memo[id(value)]
    if value_type is list:
        copied_list: list[Any] = []
        memo[id(value)] = copied_list
        copied_list.extend(_copy_declarative_value(item, memo) for item in value)
        return copied_list
    if value_type is dict:
        copied_dict: dict[Any, Any] = {}
        memo[id(value)] = copied_dict
        for key, item in value.items():
            copied_dict[key] = _copy_declarative_value(item, memo)
        return copied_dict
    if value_type is set:
        copied_set: set[Any] = set()
        memo[id(value)] = copied_set
        copied_set.update(_copy_declarative_value(item, memo) for item in value)
        return copied_set
    if value_type is bytearray:
        copied_bytes = bytearray(value)
        memo[id(value)] = copied_bytes
        return copied_bytes
    if value_type is tuple:
        copied_tuple = tuple(_copy_declarative_value(item, memo) for item in value)
        # A tuple containing mutable containers that refer back to it is
        # memoized by the inner visit; returning that copy keeps the cycle exact.
        if id(value) in memo:
            return memo[id(value)]
        memo[id(value)] = copied_tuple
        return copied_tuple
    copied_mapping: dict[Any, Any] = {}
    proxy: MappingProxyType = MappingProxyType(copied_mapping)
    memo[id(value)] = proxy
    for key, item in value.items():
        copied_mapping[key] = _copy_declarative_value(item, memo)
    return proxy


# Every value a `ge`/`le`/`gt`/`lt` bound may compare against: the numeric
# family plus the temporal scalars. `bool` is excluded on purpose (it is an
# `int` subclass but never a meaningful bound).
type BoundValue = int | float | Decimal | timedelta | datetime | date

# The numeric types a `Field(multiple_of=...)` step may hold. Declaration
# validation excludes `bool` (an `int` subclass but never a quantity).
type MultipleOfValue = int | float | Decimal


def _bound_family(value: object) -> Literal["numeric", "timedelta", "datetime", "date"] | None:
    """Classify a `ge`/`le`/`gt`/`lt` bound by the value family it constrains.

    ``datetime`` is checked before ``date`` because every ``datetime`` is also
    a ``date``; checking the subclass first keeps a timestamp bound in its own
    family. `bool` is rejected rather than reported as numeric, even though
    Python classes it as an ``int``.

    Args:
        value: The declared bound value.

    Returns:
        The family name, or None when the value cannot be a bound.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return "numeric"
    if isinstance(value, timedelta):
        return "timedelta"
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, date):
        return "date"
    return None


def _format_bound(value: BoundValue) -> str:
    """Render a bound in the wire form ``coerce_value`` reads back.

    Temporal bounds render as ISO 8601 (``2025-01-15``, ``2025-01-15T10:30:00``,
    ``PT1H30M``) so a reported bound is unambiguous and can be pasted into an
    environment value. An Enum bound uses its member value's spelling, which is
    what Enum coercion matches. Numeric bounds keep their natural spelling.
    """
    if isinstance(value, Enum):
        return str(value.value)
    if isinstance(value, timedelta):
        return _format_timedelta_iso8601(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if type(value) is int:
        # Decimal renders the same digits without CPython's int/string limit.
        return str(Decimal(value))
    return str(value)


def _validate_multiple_of_step(step: object) -> MultipleOfValue:
    """Validate a declared `Field(multiple_of=...)` step and return it.

    The checks run in this order so a signaling `NaN` is reported as
    non-finite rather than raising an obscure `decimal.InvalidOperation` from
    the ordering comparison, and any invalid step is rejected before it can
    reach the loader. A step is a positive, finite quantity: zero and negative
    steps have no exact divisibility meaning, and an infinite or `NaN` step
    could never divide a value.

    Args:
        step: The declared step.

    Returns:
        The step unchanged, typed as a supported numeric value.

    Raises:
        TypeError: If *step* is `bool` or is not an `int`, `float`, or
            `Decimal`.
        ValueError: If *step* is non-finite or is not greater than zero.
    """
    if isinstance(step, bool) or not isinstance(step, (int, float, Decimal)):
        raise TypeError(f"multiple_of must be int, float, or Decimal, got {type(step).__name__}")
    if isinstance(step, float) and not math.isfinite(step):
        raise ValueError(f"multiple_of must be finite, got {step}")
    if isinstance(step, Decimal) and not step.is_finite():
        raise ValueError(f"multiple_of must be finite, got {step}")
    if step <= 0:
        raise ValueError(f"multiple_of must be greater than zero, got {step}")
    return step


def _bounds_conflict(lower: BoundValue, upper: BoundValue, *, inclusive: bool) -> bool:
    """Whether *lower* leaves no room below *upper*.

    Both bounds already share one value family (mixed families are rejected
    first), so the comparison is well defined; ``operator`` keeps the shared
    union signature type-safe.
    """
    if operator.gt(lower, upper):
        return True
    return inclusive and operator.eq(lower, upper)


# Characters that would let a declared example break out of the comment or
# value line it is written to: ASCII C0 controls, DEL, the C1 block (which
# includes NEL, U+0085), and the Unicode line/paragraph separators. `.env`
# readers treat several of these as line breaks.
_FORBIDDEN_EXAMPLE_CHARACTERS: re.Pattern[str] = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _normalize_choices(choices: Sequence[Any] | None) -> list[Any] | None:
    """Validate a declared `choices` argument and snapshot it into a list.

    A declaration is a sequence of allowed values, never a single
    string/bytes value: iterating one of those would silently turn it into a
    per-character member list. Sets and other non-sequences are rejected for
    the same reason — there is no ordered member list to validate against —
    and every accepted sequence is copied, including any nested built-in
    containers (`list`, `dict`, `set`, `bytearray`, `tuple` elements, and
    `MappingProxyType` over a copied dict), so later mutation of the caller's
    containers cannot change the declared members or introduce a casefold
    collision after construction. Opaque objects and callables are shared by
    reference.

    The rejection message carries the type name only, never an entry: the
    values may belong to a sensitive field, and `Field()` runs before the
    metaclass knows the field annotation.

    Args:
        choices: The declared allowed values, or `None` when none are declared.

    Returns:
        An independent `list` snapshot, or `None`.

    Raises:
        TypeError: If *choices* is a `str`, `bytes`, `bytearray`, or
            `memoryview`, or is not a `Sequence`.
    """
    if choices is None:
        return None
    if isinstance(choices, (str, bytes, bytearray, memoryview)) or not isinstance(
        choices, Sequence
    ):
        raise TypeError(
            "choices must be a Sequence of allowed values (such as a list or tuple), "
            f"got {type(choices).__name__}"
        )
    return _copy_declarative_value(list(choices), {})


def _validate_example(example: str | None) -> str | None:
    """Validate an author-declared example placeholder and return it.

    Returning the value lets callers assign the validated result directly.
    The rejection messages deliberately never include the offending text:
    the characters being rejected are exactly the ones capable of forging a
    log or `.env` line through an error message.

    Args:
        example: The declared placeholder, or `None` when none is declared.
            The empty string is a valid example.

    Returns:
        The validated example, unchanged.

    Raises:
        TypeError: If *example* is neither a `str` nor `None`.
        ValueError: If *example* contains a control character or a Unicode
            line separator, which could split the generated line it is
            written to.
    """
    if example is None:
        return None
    if not isinstance(example, str):
        raise TypeError(f"example must be str or None, got {type(example).__name__}")
    if _FORBIDDEN_EXAMPLE_CHARACTERS.search(example):
        raise ValueError("example must not contain control characters or line separators")
    return example


class FieldInfo:
    """Information about a configuration field.

    This class holds all metadata about a field including its default value,
    validation constraints, and documentation. You typically don't create
    `FieldInfo` directly — use the `Field()` function instead.

    When to use directly:
        - Rarely. Use `Field()` in almost all cases.
        - When introspecting field metadata via `get_fields()`

    Attributes:
        default: Default value if env var not set (or `_MISSING` if required)
        default_factory: Callable that returns a default value (for mutable defaults).
            Must be callable and cannot be combined with `default`
        alias: Primary alternative environment variable name (overrides prefix),
            or None when the field reads its prefixed field name
        aliases: Every declared alias in priority order, as an immutable
            tuple. Empty when no alias is declared (including the legacy
            `alias=""`); `alias` is always `aliases[0]` when aliases exist.
        description: Human-readable description for documentation
        example: Author-declared public placeholder shown in the `Example`
            column of `describe()` output and in generated `.env.example`
            files. Never read from a runtime value or a secret default.
        metadata: Read-only, user-defined mapping (for example ownership or
            classification tags). Nested built-in containers inside its values
            are copied at declaration, so later mutation of the caller's
            containers cannot change the declaration; opaque values are shared
            by reference and must be treated as read-only. Never rendered by
            `describe()`, `generate_env_example()`, or any `repr()`
        ge: Greater-than-or-equal constraint (>=). A numeric bound for
            `int`/`float`/`Decimal` fields, or a `timedelta`, `datetime`, or
            `date` bound for the matching temporal field.
        le: Less-than-or-equal constraint (<=), same accepted value families.
        gt: Greater-than constraint (>), same accepted value families.
        lt: Less-than constraint (<), same accepted value families.
        multiple_of: Positive, finite exact-divisibility step for numeric fields
        reject_blank: Whether an empty or whitespace-only resolved value is
            rejected for a `str` or `SecretStr` field (default False)
        min_length: Minimum string length
        max_length: Maximum string length
        regex: Regular expression pattern to match
        starts_with: Required string prefix
        ends_with: Required string suffix
        strip: Strip mode for raw string and date values (bool, char-set str, or re.Pattern)
        choices: Snapshot of the declared allowed values, stored as a `list`
            so later mutation of the caller's sequence or of nested built-in
            containers inside it cannot change the declared members. Opaque
            entries are shared by reference. `None` when no choices were
            declared
        case_sensitive: Whether plain-string matching (``Literal[...]`` members
            and ``choices`` entries) is case-sensitive (default True). When
            False, inputs match via ``str.casefold()`` and normalize to the
            canonical declared spelling
        validator: Custom validation/transformation hook
        before_validators: `field_validator(mode="before")` hooks attached to
            this field (wired by the metaclass, not settable via `Field()`)
        after_validators: `field_validator(mode="after")` hooks attached to
            this field (wired by the metaclass, not settable via `Field()`)
        min_items: Minimum items in a collection
        max_items: Maximum items in a collection
        uuid_version: Required UUID version (1, 3, 4, or 5)
        separator: Non-empty delimiter string for parsing list/set/tuple/dict from
            string (default ",")
        drop_empty: Whether blank items produced by a leading, trailing, or
            repeated separator are dropped from a delimited ``list``, ``set``,
            or variadic ``tuple`` value (default False)
        url_unquote: Whether to URL-unquote SecretStr values; `Field(url_unquote=None)`
            stores the fallback `True` and inherits the class-level
            `url_unquote_secrets` setting at load time
        interpolate: Whether `${VAR}` references are resolved in dotfile values and
            literal string defaults; `Field(interpolate=None)` stores the
            fallback `True` and inherits the class-level `interpolate_values`
            setting at load time
        finite: Tri-state finiteness override for `float`/`Decimal` values.
            `True` rejects `NaN` and `+inf`/`-inf`, `False` accepts them on an
            unbounded field, and `None` inherits the owning section's
            `allow_non_finite` policy at
            load/introspection time (resolved to a `bool` by
            `with_class_defaults()`)
        resolve_path: Whether a `Path` value is expanded and resolved
        require_exists: Whether a `Path` value must exist
        require_file: Whether a `Path` value must be a regular file
        require_dir: Whether a `Path` value must be a directory
        resolve_relative_to: The directory a relative `Path` value anchors to:
            the process working directory (default) or the load's resolved
            `env_dir`
        sensitive: Whether the field's value is masked in errors, ``repr()``,
            ``describe()``, and generated `.env.example` output (default False).
            On the resolved snapshot a schema walk yields, this also reflects
            an enclosing nested section declared ``sensitive=True``.
        required: Whether the field is required (computed from default)

    See Also:
        - [`Field`][dotenvmodel.fields.Field]: The function you should use to create fields.
    """

    # Instance attribute type annotations
    default: Any
    default_factory: Callable[[], Any] | None
    alias: str | None
    aliases: tuple[str, ...]
    description: str | None
    example: str | None
    metadata: Mapping[str, Any]
    ge: BoundValue | None
    le: BoundValue | None
    gt: BoundValue | None
    lt: BoundValue | None
    multiple_of: MultipleOfValue | None
    reject_blank: bool
    min_length: int | None
    max_length: int | None
    regex: str | None
    _compiled_regex: re.Pattern[str] | None
    starts_with: str | None
    ends_with: str | None
    strip: bool | str | re.Pattern[str] | None
    choices: list[Any] | None
    case_sensitive: bool
    validator: Callable[[Any, ValidatorContext], Any] | None
    before_validators: list[_ValidatorHook]
    after_validators: list[_ValidatorHook]
    min_items: int | None
    max_items: int | None
    uuid_version: int | None
    separator: str
    drop_empty: bool
    _url_unquote: bool
    _url_unquote_inherited: bool
    _interpolate: bool
    _interpolate_inherited: bool
    finite: bool | None
    resolve_path: bool
    require_exists: bool
    require_file: bool
    require_dir: bool
    resolve_relative_to: Literal["cwd", "env_dir"]
    sensitive: bool
    required: bool
    _explicit_required: bool

    def __init__(
        self,
        default: Any = _MISSING,
        *,
        default_factory: Callable[[], Any] | None = None,
        alias: str | Sequence[str] | None = None,
        description: str | None = None,
        example: str | None = None,
        # User-defined metadata
        metadata: Mapping[str, Any] | None = None,
        # Bound validation
        ge: BoundValue | None = None,
        le: BoundValue | None = None,
        gt: BoundValue | None = None,
        lt: BoundValue | None = None,
        multiple_of: MultipleOfValue | None = None,
        # String validation
        reject_blank: bool = False,
        min_length: int | None = None,
        max_length: int | None = None,
        regex: str | None = None,
        starts_with: str | None = None,
        ends_with: str | None = None,
        # String processing
        strip: bool | str | re.Pattern[str] | None = None,
        # General validation
        choices: Sequence[Any] | None = None,
        # Case-insensitive plain-string member matching
        case_sensitive: bool = True,
        # Custom validation
        validator: Callable[[Any, ValidatorContext], Any] | None = None,
        # Collection validation
        min_items: int | None = None,
        max_items: int | None = None,
        # UUID validation
        uuid_version: int | None = None,
        # Collection parsing
        separator: str = ",",
        drop_empty: bool = False,
        # SecretStr options
        url_unquote: bool | None = None,
        # Value fidelity options
        interpolate: bool | None = None,
        # Numeric finiteness override
        finite: bool | None = None,
        # Path options
        resolve_path: bool = True,
        require_exists: bool = False,
        require_file: bool = False,
        require_dir: bool = False,
        resolve_relative_to: Literal["cwd", "env_dir"] = "cwd",
        # Display/security options
        sensitive: bool = False,
    ) -> None:
        # Validate that only one default mechanism is used. The ellipsis is a
        # default spelling (`Field(...)`), so combining it with a factory is
        # the same conflict as passing a literal default.
        if default is not _MISSING and default_factory is not None:
            raise ValueError("Cannot specify both 'default' and 'default_factory'")

        # Reject a non-callable factory at declaration instead of failing
        # later with a raw TypeError when the loader resolves the default.
        if default_factory is not None and not callable(default_factory):
            raise TypeError(
                f"default_factory must be callable, got {type(default_factory).__name__}"
            )

        # Preserve explicit ellipsis (`Field(...)`) before normalizing it to
        # `_MISSING` so `Optional[T] = Field(...)` stays required (matching
        # `Required` and bare `...`), while `Optional[T] = Field()` still
        # defaults to `None`.
        explicit_required = default is ...
        if default is ...:
            default = _MISSING

        # Validate ge/le/gt/lt bound types and the value family they constrain.
        bounds: list[tuple[str, BoundValue, str]] = []
        for param_name, param_value in (("ge", ge), ("le", le), ("gt", gt), ("lt", lt)):
            if param_value is None:
                continue
            family = _bound_family(param_value)
            if family is None:
                raise TypeError(
                    f"{param_name} must be int, float, Decimal, timedelta, datetime, or date, "
                    f"got {type(param_value).__name__}"
                )
            if family == "numeric":
                # A NaN bound never compares true, so it would silently disable
                # the constraint (and hide itself from the contradiction checks
                # below). Infinite bounds remain valid.
                if isinstance(param_value, float) and math.isnan(param_value):
                    raise ValueError(f"{param_name} cannot be NaN")
                if isinstance(param_value, Decimal) and param_value.is_nan():
                    raise ValueError(f"{param_name} cannot be NaN")
            bounds.append((param_name, param_value, family))

        # One field holds one scalar family, so every bound must name the same
        # one: a date bound can never order a timedelta value.
        if len({family for _, _, family in bounds}) > 1:
            declared_bounds = ", ".join(
                f"{param_name}={_format_bound(param_value)} ({family})"
                for param_name, param_value, family in bounds
            )
            raise ValueError(
                f"ge, le, gt, and lt bounds must all constrain the same value family; "
                f"got {declared_bounds}"
            )

        # A naive and a timezone-aware datetime raise TypeError when compared,
        # so a field that mixes them could never satisfy its own bounds. A
        # ``tzinfo`` whose ``utcoffset()`` is ``None`` is naive, exactly as
        # ``datetime`` itself treats it.
        aware_bounds = {
            bound.utcoffset() is not None for _, bound, _ in bounds if isinstance(bound, datetime)
        }
        if len(aware_bounds) > 1:
            raise ValueError(
                "datetime bounds must be either all timezone-aware or all naive; "
                "a naive and an aware datetime cannot be compared"
            )

        # Validate the divisibility step now that its own numeric checks are
        # independent of the bound-family question handled below.
        if multiple_of is not None:
            multiple_of = _validate_multiple_of_step(multiple_of)

        # Validate length/size constraint types
        for param_name, param_value in [
            ("min_length", min_length),
            ("max_length", max_length),
            ("min_items", min_items),
            ("max_items", max_items),
        ]:
            if param_value is not None and (not isinstance(param_value, int) or param_value < 0):
                raise ValueError(
                    f"{param_name} must be a non-negative integer, got {param_value!r}"
                )

        # Validate UUID version
        if uuid_version is not None and uuid_version not in (1, 3, 4, 5):
            raise ValueError(f"uuid_version must be 1, 3, 4, or 5, got {uuid_version}")

        # Validate string affix constraint types
        for param_name, param_value in [("starts_with", starts_with), ("ends_with", ends_with)]:
            if param_value is not None and not isinstance(param_value, str):
                raise TypeError(f"{param_name} must be str, got {type(param_value).__name__}")

        # Validate strip mode
        if strip is not None:
            if isinstance(strip, str):
                if not strip:
                    raise ValueError(f"strip must be a non-empty string, got {strip!r}")
            elif isinstance(strip, re.Pattern):
                if isinstance(strip.pattern, bytes):
                    raise TypeError(
                        f"strip re.Pattern must use a str pattern, got a bytes pattern: {strip.pattern!r}"
                    )
            elif not isinstance(strip, bool):
                raise TypeError(
                    f"strip must be bool, str, or re.Pattern, got {type(strip).__name__}"
                )

        # Validate custom validator is callable
        if validator is not None and not callable(validator):
            raise TypeError(f"validator must be callable, got {type(validator).__name__}")

        # Validate the tri-state class-policy overrides: None inherits the
        # class-level setting, anything else must be a real bool so a
        # misspelled string such as "false" cannot silently read as truthy.
        for option_name, option_value in (
            ("url_unquote", url_unquote),
            ("interpolate", interpolate),
            ("finite", finite),
        ):
            if option_value is not None and not isinstance(option_value, bool):
                raise TypeError(
                    f"{option_name} must be bool or None, got {type(option_value).__name__}"
                )

        # A bounded numeric field always requires a finite value (NaN compares
        # false against every bound), so permitting non-finite values on one
        # would declare a constraint the loader can never honour.
        if finite is False and bounds:
            raise ValueError(
                "finite=False cannot be combined with ge, le, gt, or lt bounds; "
                "a bounded field always requires a finite value"
            )

        # A multiple_of step divides a finite quantity by definition, so the
        # same contradiction applies to it. Checked after the step's own
        # validity so an invalid step is reported as such.
        if finite is False and multiple_of is not None:
            raise ValueError(
                "finite=False cannot be combined with multiple_of; "
                "a value constrained to a step always requires a finite value"
            )

        # One field holds one value family, and a step only divides a number.
        # Temporal bounds already imply a temporal field, which multiple_of
        # could never constrain, so reject the combination at declaration.
        if multiple_of is not None:
            temporal_bounds = [
                f"{param_name}={_format_bound(bound)}"
                for param_name, bound, family in bounds
                if family != "numeric"
            ]
            if temporal_bounds:
                raise ValueError(
                    "multiple_of requires a numeric field; it cannot be combined with "
                    f"the temporal bound(s) {', '.join(temporal_bounds)}"
                )

        # Path options: each is a strict bool so a misspelled string cannot
        # silently read as truthy, and a path cannot be required to be both a
        # file and a directory.
        for option_name, option_value in (
            ("resolve_path", resolve_path),
            ("require_exists", require_exists),
            ("require_file", require_file),
            ("require_dir", require_dir),
        ):
            if not isinstance(option_value, bool):
                raise TypeError(f"{option_name} must be bool, got {type(option_value).__name__}")
        if require_file and require_dir:
            raise ValueError(
                "require_file and require_dir cannot both be True; a path is either a "
                "file or a directory, never both"
            )
        # `resolve_relative_to` names the directory a relative path anchors to,
        # which is only meaningful while the path is being resolved.
        if not isinstance(resolve_relative_to, str):
            raise TypeError(
                f"resolve_relative_to must be str, got {type(resolve_relative_to).__name__}"
            )
        if resolve_relative_to not in ("cwd", "env_dir"):
            raise ValueError(
                f"resolve_relative_to must be 'cwd' or 'env_dir', got {resolve_relative_to!r}"
            )
        if not resolve_path and resolve_relative_to != "cwd":
            raise ValueError(
                "resolve_relative_to='env_dir' requires resolve_path=True; a path that "
                "is never resolved cannot anchor to the env_dir"
            )

        # Validate the sensitive display flag
        if not isinstance(sensitive, bool):
            raise TypeError(f"sensitive must be bool, got {type(sensitive).__name__}")

        if not isinstance(case_sensitive, bool):
            raise TypeError(f"case_sensitive must be bool, got {type(case_sensitive).__name__}")

        # A plain bool, so a misspelled string such as "false" cannot silently
        # read as truthy and reject values the author meant to accept. The
        # message names only the type: the value may be credential-shaped and
        # must never be echoed.
        if not isinstance(reject_blank, bool):
            raise TypeError(f"reject_blank must be bool, got {type(reject_blank).__name__}")

        # A plain bool, so a misspelled string such as "false" cannot silently
        # read as truthy and drop items the author meant to keep.
        if not isinstance(drop_empty, bool):
            raise TypeError(f"drop_empty must be bool, got {type(drop_empty).__name__}")

        # A collection delimiter has to be usable by str.split at load time,
        # so reject a non-string or empty value here instead of letting it
        # surface as a raw error from the coercer.
        if not isinstance(separator, str):
            raise TypeError(f"separator must be str, got {type(separator).__name__}")
        if not separator:
            raise ValueError(f"separator must be a non-empty string, got {separator!r}")

        # Validate and snapshot the declared choices before anything reads
        # them, so every later check and consumer sees the stored list.
        normalized_choices = _normalize_choices(choices)

        # A case-insensitive match normalizes a matching input to one declared
        # spelling, so two plain-str choices indistinguishable under casefold
        # would make that canonical spelling depend on declaration order.
        # Report only the colliding positions (never the values): `Field()`
        # runs before the metaclass sees the field annotation, so a SecretStr
        # or other sensitive field can never leak a secret through this error.
        if not case_sensitive and normalized_choices is not None:
            colliding_indices = casefold_collision_indices(normalized_choices)
            if colliding_indices is not None:
                first_idx, second_idx = colliding_indices
                raise ValueError(
                    "case_sensitive=False requires choices to be unique under "
                    f"str.casefold(); choices entries at indices {first_idx} and "
                    f"{second_idx} have the same casefolded spelling"
                )

        # Validate the author-declared example once, here, so no renderer ever
        # has to defend against a line-breaking value.
        normalized_example = _validate_example(example)

        # Snapshot user metadata so later mutation of the caller's mapping or
        # of nested built-in containers inside its values cannot change the
        # declaration. Opaque values stay shared by reference; the read-only
        # proxy makes the exposed mapping immutable without per-access copying.
        if metadata is None:
            normalized_metadata: Mapping[str, Any] = MappingProxyType({})
        elif not isinstance(metadata, Mapping):
            raise TypeError(f"metadata must be a Mapping or None, got {type(metadata).__name__}")
        else:
            for key in metadata:
                if not isinstance(key, str):
                    raise TypeError(f"metadata keys must be str, got {type(key).__name__}")
            normalized_metadata = MappingProxyType(_copy_declarative_value(dict(metadata), {}))

        # Validate contradictory constraints
        if ge is not None and le is not None and _bounds_conflict(ge, le, inclusive=False):
            raise ValueError(
                f"ge ({_format_bound(ge)}) cannot be greater than le ({_format_bound(le)})"
            )
        if gt is not None and lt is not None and _bounds_conflict(gt, lt, inclusive=True):
            raise ValueError(f"gt ({_format_bound(gt)}) must be less than lt ({_format_bound(lt)})")
        if ge is not None and lt is not None and _bounds_conflict(ge, lt, inclusive=True):
            raise ValueError(
                f"ge ({_format_bound(ge)}) cannot be greater than or equal to lt ({_format_bound(lt)})"
            )
        if gt is not None and le is not None and _bounds_conflict(gt, le, inclusive=True):
            raise ValueError(
                f"gt ({_format_bound(gt)}) cannot be greater than or equal to le ({_format_bound(le)})"
            )
        if min_length is not None and max_length is not None and min_length > max_length:
            raise ValueError(
                f"min_length ({min_length}) cannot be greater than max_length ({max_length})"
            )
        if min_items is not None and max_items is not None and min_items > max_items:
            raise ValueError(
                f"min_items ({min_items}) cannot be greater than max_items ({max_items})"
            )

        self.default = default
        self.default_factory = default_factory
        # `aliases` is the ordered source of truth; `alias` keeps the legacy
        # scalar contract, including the preserved `alias=""` spelling.
        self.aliases = normalize_aliases(alias)
        self.alias = (
            alias if isinstance(alias, str) else (self.aliases[0] if self.aliases else None)
        )
        self.description = description
        self.example = normalized_example
        self.metadata = normalized_metadata

        # Bound constraints
        self.ge = ge
        self.le = le
        self.gt = gt
        self.lt = lt

        # Exact divisibility constraint
        self.multiple_of = multiple_of

        # String constraints
        self.reject_blank = reject_blank
        self.min_length = min_length
        self.max_length = max_length
        self.regex = regex
        # Compile regex pattern with error handling
        if regex:
            try:
                self._compiled_regex = re.compile(regex)
            except re.error as e:
                raise ValueError(f"Invalid regex pattern: {regex!r} - {e}") from e
        else:
            self._compiled_regex = None
        self.starts_with = starts_with
        self.ends_with = ends_with

        # String processing
        self.strip = strip

        # General constraints
        self.choices = normalized_choices
        self.case_sensitive = case_sensitive

        # Custom validation hook
        self.validator = validator

        # Decorator (@field_validator) hooks; the metaclass fills these in.
        # Inline Field(validator=...) stays the single hook settable here.
        self.before_validators: list[_ValidatorHook] = []
        self.after_validators: list[_ValidatorHook] = []

        # Collection constraints
        self.min_items = min_items
        self.max_items = max_items

        # UUID constraints
        self.uuid_version = uuid_version

        # Collection parsing
        self.separator = separator
        self.drop_empty = drop_empty

        # SecretStr options. `url_unquote` stays a plain bool for introspection;
        # the private flag records whether the class-level setting applies,
        # which `with_class_defaults()` resolves per load.
        self._url_unquote = True if url_unquote is None else url_unquote
        self._url_unquote_inherited = url_unquote is None

        # Value fidelity options, tri-state on the same pattern
        self._interpolate = True if interpolate is None else interpolate
        self._interpolate_inherited = interpolate is None

        # Numeric finiteness stays tri-state until `with_class_defaults()`
        # resolves it against the owning section's `allow_non_finite` policy.
        self.finite = finite

        # Path options. `require_file` / `require_dir` imply existence, so they
        # stand alone: `require_exists` narrows neither of them.
        self.resolve_path = resolve_path
        self.require_exists = require_exists
        self.require_file = require_file
        self.require_dir = require_dir
        self.resolve_relative_to = resolve_relative_to

        # Display/security options
        self.sensitive = sensitive

        # Mark if field is required
        self.required = default is _MISSING and default_factory is None
        self._explicit_required = explicit_required

    @property
    def fallback_aliases(self) -> tuple[str, ...]:
        """The declared aliases after the primary one, in priority order."""
        return self.aliases[1:]

    @property
    def bound_family(self) -> Literal["numeric", "timedelta", "datetime", "date"] | None:
        """The value family the declared `ge`/`le`/`gt`/`lt` bounds constrain.

        `None` when the field declares no bound. Every non-`None` bound shares
        one family (mixed families are rejected at construction), so the first
        declared bound names it.
        """
        for bound in (self.ge, self.le, self.gt, self.lt):
            if bound is not None:
                return _bound_family(bound)
        return None

    @property
    def url_unquote(self) -> bool:
        """The public option value.

        Assigning this on a live declaration `FieldInfo` used in a class
        definition pins that field instead of inheriting. Assigning it on a
        snapshot returned by `get_fields()` or `iter_fields()` changes only
        that snapshot and does not affect the class.
        """
        return self._url_unquote

    @url_unquote.setter
    def url_unquote(self, value: bool) -> None:
        if not isinstance(value, bool):
            raise TypeError(f"url_unquote must be bool, got {type(value).__name__}")
        self._url_unquote = value
        self._url_unquote_inherited = False

    @property
    def interpolate(self) -> bool:
        """The public option value.

        Assigning this on a live declaration `FieldInfo` used in a class
        definition pins that field instead of inheriting. Assigning it on a
        snapshot returned by `get_fields()` or `iter_fields()` changes only
        that snapshot and does not affect the class.
        """
        return self._interpolate

    @interpolate.setter
    def interpolate(self, value: bool) -> None:
        if not isinstance(value, bool):
            raise TypeError(f"interpolate must be bool, got {type(value).__name__}")
        self._interpolate = value
        self._interpolate_inherited = False

    def _isolated_copy(self) -> "FieldInfo":
        """Return an independent snapshot of this declaration for introspection.

        Built-in mutable containers are isolated: the `default` through
        `smart_deepcopy` (preserving the `_MISSING` sentinel identity and the
        documented loud failure on an uncopyable literal default), `choices` and
        `metadata` values through the structural declarative copier, and the
        validator-hook lists as fresh lists. Frozen `_ValidatorHook` objects,
        callables, immutable scalars, bounds, regexes, types, and opaque metadata
        values or choice entries remain shared by reference and must be treated
        as read-only; mutating a shared opaque object can still affect matching,
        rendering, or loading where it is read. `default_factory` is not
        invoked.

        Mutating copied snapshot containers or snapshot attributes cannot
        change the declaring class's schema, loading, redaction, `describe()`
        output, or generated `.env.example`. Runtime configuration belongs in
        `Field(...)` declarations, not in mutation of an inspection result.
        """
        snapshot = copy.copy(self)
        snapshot.default = _MISSING if self.default is _MISSING else smart_deepcopy(self.default)
        memo: dict[int, Any] = {}
        if self.choices is not None:
            snapshot.choices = _copy_declarative_value(self.choices, memo)
        snapshot.metadata = MappingProxyType(_copy_declarative_value(dict(self.metadata), memo))
        snapshot.before_validators = list(self.before_validators)
        snapshot.after_validators = list(self.after_validators)
        return snapshot

    def with_class_defaults(
        self,
        *,
        url_unquote: bool,
        interpolate: bool,
        allow_non_finite: bool = True,
        inherited_sensitive: bool = False,
        always_copy: bool = False,
    ) -> "FieldInfo":
        """Resolve inherited field options against the section's effective settings.

        `url_unquote`, `interpolate`, and `finite` are tri-state at the
        `Field()` level: unset inherits the section's resolved policy, while an
        explicit value wins. Resolving here — once per field per load, against
        the section policies in force (which a nested section inherits from its
        enclosing section unless overridden by the nested class or an
        intermediate base/mixin) — hands the coercion pipeline a snapshot whose
        `url_unquote`, `interpolate`, and `finite` already hold their effective
        values.

        Sensitivity is resolved the same way, but monotonically: a leaf inside
        a section declared `Field(sensitive=True)` is sensitive even when its
        own declaration is not, because the enclosing section can never be
        displayed or reported in plaintext. This snapshot is therefore the
        single source of truth every schema-driven surface reads.

        Args:
            url_unquote: The section's effective `url_unquote_secrets` policy.
            interpolate: The section's effective `interpolate_values` policy.
            allow_non_finite: The section's effective `allow_non_finite`
                policy; an unset `finite` resolves to its negation. Defaults
                to the backward-compatible permissive policy.
            inherited_sensitive: Whether an enclosing nested section is
                declared `sensitive=True`. The resolved snapshot is sensitive
                when either the enclosing section or this field is.
            always_copy: When True, always return an isolated snapshot from
                `_isolated_copy()` with the resolved values applied, so public
                introspection callers cannot mutate the class's live
                declaration. When False, keep the cheap shallow-copy path that
                returns this same object when every option already holds its
                effective value.

        Returns:
            This same object when *always_copy* is False and every option
            already holds its effective value, else a copy carrying the
            resolved values.

        Raises:
            TypeError: If any boolean option is not a `bool`, or if
                *always_copy* is True and the literal default cannot be
                deep-copied.
        """
        for option_name, option_value in (
            ("url_unquote", url_unquote),
            ("interpolate", interpolate),
            ("allow_non_finite", allow_non_finite),
            ("inherited_sensitive", inherited_sensitive),
            ("always_copy", always_copy),
        ):
            if not isinstance(option_value, bool):
                raise TypeError(f"{option_name} must be bool, got {type(option_value).__name__}")

        effective_url_unquote = url_unquote if self._url_unquote_inherited else self.url_unquote
        effective_interpolate = interpolate if self._interpolate_inherited else self.interpolate
        effective_finite = self.finite if self.finite is not None else not allow_non_finite
        effective_sensitive = self.sensitive or inherited_sensitive
        if (
            not always_copy
            and self.url_unquote == effective_url_unquote
            and self.interpolate == effective_interpolate
            and self.finite == effective_finite
            and self.sensitive == effective_sensitive
        ):
            return self
        resolved = self._isolated_copy() if always_copy else copy.copy(self)
        resolved._url_unquote = effective_url_unquote
        resolved._interpolate = effective_interpolate
        resolved._url_unquote_inherited = False
        resolved._interpolate_inherited = False
        resolved.finite = effective_finite
        resolved.sensitive = effective_sensitive
        return resolved

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, FieldInfo) or type(self) is not type(other):
            return NotImplemented
        return (
            (self.default is other.default or self.default == other.default)
            and self.default_factory == other.default_factory
            and self.alias == other.alias
            and self.aliases == other.aliases
            and self.description == other.description
            and self.example == other.example
            and self.metadata == other.metadata
            and self.ge == other.ge
            and self.le == other.le
            and self.gt == other.gt
            and self.lt == other.lt
            and self.multiple_of == other.multiple_of
            and self.reject_blank == other.reject_blank
            and self.min_length == other.min_length
            and self.max_length == other.max_length
            and self.regex == other.regex
            and self.starts_with == other.starts_with
            and self.ends_with == other.ends_with
            and self.strip == other.strip
            and self.choices == other.choices
            and self.case_sensitive == other.case_sensitive
            and self.validator == other.validator
            and self.before_validators == other.before_validators
            and self.after_validators == other.after_validators
            and self.min_items == other.min_items
            and self.max_items == other.max_items
            and self.uuid_version == other.uuid_version
            and self.separator == other.separator
            and self.drop_empty == other.drop_empty
            and self._url_unquote == other._url_unquote
            and self._url_unquote_inherited == other._url_unquote_inherited
            and self._interpolate == other._interpolate
            and self._interpolate_inherited == other._interpolate_inherited
            and self.finite == other.finite
            and self.resolve_path == other.resolve_path
            and self.require_exists == other.require_exists
            and self.require_file == other.require_file
            and self.require_dir == other.require_dir
            and self.resolve_relative_to == other.resolve_relative_to
            and self.sensitive == other.sensitive
            and self.required == other.required
            and self._explicit_required == other._explicit_required
        )

    def get_default(self) -> Any:
        """Get the default value for this field.

        Literal defaults pass through ``smart_deepcopy`` so every load
        receives an independent value: mutating one instance's default
        cannot leak into other instances or future loads (pydantic parity).
        Literal defaults must therefore be deep-copyable — a default
        holding state ``copy.deepcopy`` cannot handle (a lock, a socket)
        raises here; use ``default_factory`` for such values. Immutable
        defaults are returned as-is. ``default_factory`` is invoked on
        every load and its result is normally handed out as-is: if the
        factory returns a shared object, that object stays shared. During
        default resolution, a scalar ``Path`` is finalized when its options
        apply, and a collection whose annotation holds ``Path`` elements is
        rebuilt while an active path option applies (``resolve_path``,
        ``require_exists``, ``require_file``, or ``require_dir``;
        ``resolve_relative_to="env_dir"`` implies ``resolve_path``). This
        finalizes the elements without writing to the factory's object or to
        ``default`` itself. A value with every path option turned off is still
        handed out as-is.
        """
        if self.default_factory is not None:
            return self.default_factory()
        if self.default is _MISSING:
            return _MISSING
        return smart_deepcopy(self.default)

    @property
    def has_default(self) -> bool:
        """Check if this field has a default value."""
        return not self.required

    def __repr__(self) -> str:
        parts = []
        if self.default is not _MISSING:
            # A sensitive field's literal default is masked; the raw value
            # lives on the descriptor and is only withheld from display.
            parts.append("default=<secret>" if self.sensitive else f"default={self.default!r}")
        if self.default_factory is not None:
            parts.append(f"default_factory={self.default_factory!r}")
        if self.alias:
            parts.append(f"alias={self.alias!r}")
        if self.fallback_aliases:
            parts.append(f"fallback_aliases={self.fallback_aliases!r}")
        if self.description:
            parts.append(f"description={self.description!r}")
        if self.example is not None:
            parts.append(f"example={self.example!r}")

        # Add constraints
        if self.ge is not None:
            parts.append(f"ge={self.ge}")
        if self.le is not None:
            parts.append(f"le={self.le}")
        if self.gt is not None:
            parts.append(f"gt={self.gt}")
        if self.lt is not None:
            parts.append(f"lt={self.lt}")
        if self.multiple_of is not None:
            parts.append(f"multiple_of={_format_bound(self.multiple_of)}")
        if self.reject_blank:
            parts.append("reject_blank=True")
        if self.min_length is not None:
            parts.append(f"min_length={self.min_length}")
        if self.max_length is not None:
            parts.append(f"max_length={self.max_length}")
        if self.regex is not None:
            parts.append(f"regex={self.regex!r}")
        if self.starts_with is not None:
            parts.append(f"starts_with={self.starts_with!r}")
        if self.ends_with is not None:
            parts.append(f"ends_with={self.ends_with!r}")
        if self.strip is not None:
            parts.append(f"strip={self.strip!r}")
        if self.choices is not None:
            parts.append(
                "choices=<secret>"
                if self.sensitive and self.choices
                else f"choices={self.choices!r}"
            )
        if not self.case_sensitive:
            parts.append("case_sensitive=False")
        if self.validator is not None:
            parts.append(f"validator={_validator_name(self.validator)}")
        if self.min_items is not None:
            parts.append(f"min_items={self.min_items}")
        if self.max_items is not None:
            parts.append(f"max_items={self.max_items}")
        if self.uuid_version is not None:
            parts.append(f"uuid_version={self.uuid_version}")
        if self.separator != ",":  # Only show if non-default
            parts.append(f"separator={self.separator!r}")
        if self.drop_empty:
            parts.append("drop_empty=True")
        if self.url_unquote is not True:
            parts.append(f"url_unquote={self.url_unquote!r}")
        if self.interpolate is not True:
            parts.append(f"interpolate={self.interpolate!r}")
        if self.finite is not None:
            parts.append(f"finite={self.finite!r}")
        if not self.resolve_path:
            parts.append("resolve_path=False")
        if self.require_exists:
            parts.append("require_exists=True")
        if self.require_file:
            parts.append("require_file=True")
        if self.require_dir:
            parts.append("require_dir=True")
        if self.resolve_relative_to != "cwd":
            parts.append(f"resolve_relative_to={self.resolve_relative_to!r}")
        if self.sensitive:
            parts.append("sensitive=True")

        return f"FieldInfo({', '.join(parts)})"


def Field(
    default: Any = _MISSING,
    *,
    default_factory: Callable[[], Any] | None = None,
    alias: str | Sequence[str] | None = None,
    description: str | None = None,
    example: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    ge: BoundValue | None = None,
    le: BoundValue | None = None,
    gt: BoundValue | None = None,
    lt: BoundValue | None = None,
    multiple_of: MultipleOfValue | None = None,
    reject_blank: bool = False,
    min_length: int | None = None,
    max_length: int | None = None,
    regex: str | None = None,
    starts_with: str | None = None,
    ends_with: str | None = None,
    strip: bool | str | re.Pattern[str] | None = None,
    choices: Sequence[Any] | None = None,
    case_sensitive: bool = True,
    validator: Callable[[Any, ValidatorContext], Any] | None = None,
    min_items: int | None = None,
    max_items: int | None = None,
    uuid_version: int | None = None,
    separator: str = ",",
    drop_empty: bool = False,
    url_unquote: bool | None = None,
    interpolate: bool | None = None,
    finite: bool | None = None,
    resolve_path: bool = True,
    require_exists: bool = False,
    require_file: bool = False,
    require_dir: bool = False,
    resolve_relative_to: Literal["cwd", "env_dir"] = "cwd",
    sensitive: bool = False,
) -> Any:
    """Define a configuration field with validation and default values.

    When to use:
        - Always use `Field()` (or `Required`) to define config fields
        - Use `Field()` with no arguments for a required string field
        - Use `Field(...)` (ellipsis) for any required field — Pydantic-style
        - Use `Field(default=value)` for optional fields with defaults

    When to use `default` vs `default_factory`:
        - Use `default` for immutable values (str, int, float, bool, None).
          Literal defaults must be deep-copyable (each load deep-copies
          them); use `default_factory` for values that are not
        - Mutable `default` values (list, dict, set) are safe — each load
          deep-copies them — but `default_factory` avoids that per-load
          copy cost
        - `default_factory` is invoked on every load and its result is
          normally handed out as-is. Construct new values inside the
          factory; a factory returning a shared object keeps it shared.
          During default resolution, a scalar `Path` is finalized when its
          options apply, and a collection whose annotation holds `Path`
          elements is rebuilt while an active path option applies, without
          writing to the factory's object. See the `resolve_path` /
          `require_exists` / `require_file` / `require_dir` /
          `resolve_relative_to` arguments.

    Args:
        default: Default value if environment variable not set. Omit for
            required non-`Optional` fields (`Optional[T]` defaults to `None`).
            Pass `...` (ellipsis) to mark any field explicitly required,
            including `Optional[T]` and `Optional[NestedConfig]` annotations
            (equivalent to `Required` and bare `...`). Use a value for optional
            fields with a default. Literal defaults must be deep-copyable
            (deep-copied per load and when inspection snapshots are built), so
            an uncopyable literal default raises `TypeError` on inspection
            (`get_fields()`, `iter_fields()`) as well as at load; use
            `default_factory` for values that are not (locks, sockets).
        default_factory: Callable that returns a default value. Prefer this over a
            mutable `default` (e.g. a list or dict) to avoid the per-load deep-copy
            cost; the factory is invoked on every load and its result is normally
            handed out as-is, subject to the Path finalization described above.
            Construct new values inside the factory. Must be callable, and cannot
            be combined with `default` (including `Field(...)`).
            Example: `default_factory=list`
        alias: Alternative environment variable name(s) to read from. A `str`
            declares one alias; an ordered `Sequence[str]` (list or tuple)
            declares a fallback list tried in order. When set, the field name
            is not used for env var lookup and `env_prefix` is NOT applied.
            Lookup prefers the higher-priority source across every alias
            before falling back to the other source, so a committed `.env`
            value cannot silently override a fallback alias set in the
            process environment (or vice versa under `override=True`).
            Rejects `bytes`/`bytearray`, unordered `set`/`frozenset`, empty
            sequences, blank or non-`str` entries, and duplicate names.
            Example: `alias="DATABASE_URL"` reads from `DATABASE_URL`
            regardless of prefix; `alias=["NEW_KEY", "OLD_KEY"]` reads
            `NEW_KEY` first and falls back to `OLD_KEY`.
        description: Human-readable description shown in `describe()` output and
            `generate_env_example()` files. Useful for team documentation.
        example: Author-declared public placeholder shown in the `Example` column
            of `describe()` output and in generated `.env.example` files. Must be
            a `str` or `None`; the empty string is valid. Control characters and
            Unicode line separators are rejected so an example can never forge a
            second line. Never reads a runtime value or a secret default, so it
            is safe to declare on a sensitive field. Example:
            `example="sk-your-key-here"`
        metadata: Read-only, user-defined mapping attached to the field, for
            example ownership or classification tags, discoverable through
            `FieldInfo.metadata` and `FieldSpec.metadata`. Keys must be
            `str`; the mapping is snapshotted into an immutable
            `MappingProxyType`, so later mutation of the caller's dict does
            not change it, and redeclaring the field replaces it. Nested
            built-in containers inside its values are copied, while opaque
            values (for example locks, modules, or custom objects) and
            callables are shared references and must be treated as read-only.
            It is never rendered by `describe()`, `generate_env_example()`, or
            any `repr()`. Example: `metadata={"owner": "platform"}`
        ge: Greater than or equal to (>=). For int, float, Decimal, timedelta,
            datetime, and date fields; the bound's value family must match the
            field's declared type.
            Example: `ge=1` ensures value >= 1, `ge=timedelta(minutes=5)`
            ensures a duration is at least five minutes
        le: Less than or equal to (<=). For int, float, Decimal, timedelta,
            datetime, and date fields.
            Example: `le=65535` ensures value <= 65535
        gt: Greater than (>). For int, float, Decimal, timedelta, datetime,
            and date fields.
            Example: `gt=0` ensures value > 0
        lt: Less than (<). For int, float, Decimal, timedelta, datetime, and
            date fields.
            Example: `lt=100` ensures value < 100
        multiple_of: Value must be an exact integer multiple of this step. For
            int, float, Decimal, their `Optional` forms, and disjoint
            `Literal | Scalar` unions whose scalar arm is one of them. The step
            must be a positive, finite `int`, `float`, or `Decimal`. Comparison
            is exact: a float step is read as the decimal it spells, so `0.1`
            means one tenth and `0.3` is a multiple of it, never a binary
            approximation. A value constrained to a step must be finite, and
            `finite=False` cannot be combined with it.
            Example: `multiple_of=Decimal("0.01")` for whole currency cents
        reject_blank: Reject a resolved value that is empty or contains only
            Unicode whitespace. Applies to `str` and `SecretStr` fields,
            including their `Optional` forms and PEP 695 aliases; declaring it
            on any other resolvable annotation raises `TypeError` when the class
            is defined, while a deferred alias that resolves to an unsupported
            type raises `TypeCoercionError` at load time. The check runs on a
            resolved, non-`None` value before `min_length`, and accepts any
            value holding at least one non-whitespace character, so
            `strip=False` keeps valid surrounding whitespace intact. Existing
            empty-value handling still runs first: a required or defaulted `str`
            keeps `""` and fails this check, an unrequired `Optional[str]` or
            `Optional[SecretStr]` turns `""` into `None`, and a defaulted
            `SecretStr` resolves its default when empty handling produces no
            value. Skipped by `validate=False`, like the other built-in constraints.
            Example: `reject_blank=True` for a token that must carry a value
        min_length: Minimum string length (inclusive). For str and SecretStr fields.
            Example: `min_length=8` ensures string is at least 8 characters
        max_length: Maximum string length (inclusive). For str and SecretStr fields.
            Example: `max_length=128` ensures string is at most 128 characters
        regex: Regular expression pattern the string must match (using `re.match`).
            For str and SecretStr fields. Example: `regex=r'^[a-z]+$'`
        starts_with: Required string prefix. For str and str subclasses (including
            SecretStr and DSN types like HttpUrl, PostgresDsn, RedisDsn).
            Example: `starts_with="sk-"` ensures the value starts with "sk-"
        ends_with: Required string suffix. For str and str subclasses (including
            SecretStr and DSN types like HttpUrl, PostgresDsn, RedisDsn).
            Example: `ends_with=".sig"` ensures the value ends with ".sig"
        strip: Strip mode applied to the raw string before coercion. Applies to
            str, SecretStr, date, their Optional forms, and str subclasses (e.g. HttpUrl):

            - `None` (default): inherit the class-level `strip_strings` setting
            - `True`: strip leading/trailing whitespace (`value.strip()`)
            - `False`: no stripping, even when the class sets `strip_strings=True`
            - non-empty str: char-set stripping (`value.strip(chars)`)
            - `re.Pattern`: remove every match (`pattern.sub("", value)`)

            Example: `strip=True` or `strip=",'\""`
        choices: Allowed values, in any `Sequence` (a list, tuple, or custom
            sequence). The env var value must be one of them (after type
            coercion). The declaration is snapshotted into `FieldInfo.choices`
            as a `list`, so mutating the sequence you passed afterwards cannot
            change the field's allowed values; nested built-in containers
            inside the entries are copied, while opaque entries are shared
            references and must be treated as read-only. A `str`, `bytes`,
            `bytearray`, `memoryview`, set, dict, generator, or scalar is
            rejected, because none of them is an ordered list of allowed
            values.
            Example: `choices=["dev", "test", "prod"]`
        case_sensitive: Whether plain-string matching is case-sensitive.
            Default True: a `Literal[...]` member or `choices` entry must be
            spelled exactly. `False` matches plain-string inputs via
            `str.casefold()` and normalizes them to the canonical declared
            spelling, so `LOG_LEVEL=debug` loads as `"DEBUG"` for
            `Literal["DEBUG", "INFO"]`. It requires a plain `str` (or
            `str | None`) field carrying `choices` with at least one
            plain-string entry, or a `Literal[...]` with at least one
            plain-string member (mixed forms such as `Literal[1, "auto"]`
            are supported). `SecretStr`/DSN types, `Enum` fields, fields with
            nothing casefoldable to match, and member lists with a casefold
            collision (`choices=["Dev", "dev"]`, `Literal["Dev", "dev"]`)
            are rejected at declaration time, since the canonical spelling
            would be ambiguous or the flag inert. Example:
            `case_sensitive=False, choices=["DEBUG", "INFO"]`
        validator: Custom hook called with the coerced, built-in-constraint-validated
            value and a `ValidatorContext`; its return value becomes the final field
            value (built-in constraints are NOT re-run on a transformed value).
            Runs even when `validate=False`, but never on None values. A `ValueError`
            or `TypeError` from the hook is wrapped in `ConstraintViolationError`.
            For sensitive fields (`SecretStr`, DSN types, collection types
            holding either, or `sensitive=True`), any hook exception is masked
            with a generic message and no exception chain. Raising
            `ConstraintViolationError` directly passes through with your custom
            message for non-sensitive fields; on a sensitive field, an exact
            `ValidationError`/`ConstraintViolationError` with
            `safe_message=True` and `value=None` surfaces its `error_msg` on a
            freshly constructed, value-masked error instead.
            Example: `validator=lambda v, ctx: v.lower()`
        min_items: Minimum number of items in a collection (list, set, tuple, dict).
            Example: `min_items=1` ensures at least one item
        max_items: Maximum number of items in a collection (list, set, tuple, dict).
            Example: `max_items=10` ensures at most 10 items
        uuid_version: Required UUID version (1, 3, 4, or 5). For UUID fields.
            Example: `uuid_version=4` ensures the UUID is version 4
        separator: Non-empty delimiter string for parsing list/set/tuple/dict from a
            string. Default is comma (","). Multi-character delimiters are
            supported. Example: `separator=";"` for semicolon-delimited
        drop_empty: Drop blank items produced by a leading, trailing, or repeated
            separator from a delimited collection, so `"a,,b,"` loads as
            `["a", "b"]` (default False leaves existing item handling unchanged).
            Applies to `list[T]`, `set[T]`, `tuple[T, ...]`, the unparameterized
            `typing.List`/`typing.Set`/`typing.Tuple` spellings, and their
            `Optional` forms; declaring it on any other annotation raises
            `TypeError`. Filtering
            happens before element coercion and before `min_items`/`max_items`
            counting, so the constraint counts the items actually kept.
            Example: `drop_empty=True`
        url_unquote: Whether to URL-unquote `SecretStr` values. Useful when
            secrets come from URL-encoded env vars. `None` (default) inherits
            the class-level `url_unquote_secrets`; `True` / `False` pin it for
            this field.
        interpolate: Whether `${VAR}` / `${VAR:-default}` references in dotfile
            values and in this field's literal string default are resolved.
            `None` (default) inherits the class-level `interpolate_values`;
            `True` / `False` pin it for this field. Use `False` when the value
            is opaque — a token, password, or JSON blob containing `$` — and
            `$` text must survive byte-for-byte. Values from the process
            environment and `load_from_dict()` are never interpolated.
        finite: Whether to reject `NaN`, `+inf`, and `-inf` on this `float` or
            `Decimal` field (including their `Optional` forms and disjoint
            `Literal` unions with a `float`/`Decimal` scalar arm). `None`
            (default) inherits the class-level `allow_non_finite` policy; `True`
            requires a finite value; `False` accepts non-finite values. Declaring
            `finite=False` together with any `ge`/`le`/`gt`/`lt` bound raises
            `ValueError`. An explicit `finite` on any other annotation is rejected
            at class definition when the annotation is resolvable, or at load when
            a deferred alias resolves.
        resolve_path: Whether to resolve Path values (expanduser + resolve).
            Default True. Set to False to keep paths raw.
        require_exists: Whether a Path field must point to an existing path.
            Default False. Implied by `require_file` and `require_dir`.
        require_file: Whether a Path field must point to a regular file (or a
            symlink to one). Default False. Implies `require_exists`, and
            applies to every Path element of a collection too. Declaring it
            on an unsupported annotation raises `TypeError` when the class is
            defined. See the validation guide's Path Checks section.
        require_dir: Whether a Path field must point to a directory (or a
            symlink to one). Default False. Implies `require_exists`, cannot
            be combined with `require_file`, and follows the same collection
            and declaration rules. See the validation guide's Path Checks
            section.
        resolve_relative_to: The directory a relative Path value anchors to.
            `"cwd"` (default) keeps the process working directory, so
            `logs/app` becomes `<cwd>/logs/app`. `"env_dir"` anchors it to the
            load's resolved `env_dir` instead, so the same value becomes
            `<env_dir>/logs/app`; a load with no `env_dir` context (such as
            `load_from_dict()`) still falls back to the working directory.
            Absolute and `~`-prefixed paths are unaffected. Requires
            `resolve_path=True` and a Path-holding annotation; combined with
            `resolve_path=False`, or declared on another type, it raises
            `ValueError` / `TypeError`.
        sensitive: Mask this field's value in error messages, `repr()`,
            `describe()`, and generated `.env.example` output, without changing
            its runtime type. Use it for secrets declared as a plain `str` (or
            another plain type) instead of `SecretStr`. Default False. A field
            typed as `SecretStr`, a DSN type, or a collection holding either is
            masked without this flag. Masking
            covers display and validation paths only: `dict()`, `post_load()`
            values, and traceback frame locals are outside the guarantee.

    Returns:
        FieldInfo instance containing field metadata. Used by the `DotEnvConfig`
        metaclass to discover and process fields.

    Raises:
        ValueError: If both `default` and `default_factory` are specified
            (including the explicit-ellipsis spelling `Field(...)`),
            if constraint values are invalid (e.g., `ge > le`, `gt >= lt`,
            `ge >= lt`, `gt >= le`, a NaN numeric bound, bounds from different
            value families, or mixed naive and timezone-aware datetime
            bounds), if `min_length > max_length`, if `uuid_version`
            is not 1/3/4/5, if `alias` is an empty sequence, contains a blank
            or repeated name, if `finite=False` is combined with any bound or
            with `multiple_of`, if `multiple_of` is non-finite or is not
            greater than zero, if `multiple_of` is combined with a temporal
            bound,
            if `case_sensitive=False` names `choices` entries that collide
            under `str.casefold()`, if `strip` is an empty string, if
            `separator` is an empty string, if
            `require_file` and `require_dir` are both True, if
            `resolve_relative_to` is not `"cwd"` or `"env_dir"`, if
            `resolve_relative_to="env_dir"` is combined with
            `resolve_path=False`, or if
            `example` contains a control character or a Unicode line separator
        TypeError: If a bound (`ge`, `le`, `gt`, `lt`) is not int, float,
            Decimal, timedelta, datetime, or date (bool is rejected), if
            `multiple_of` is not int, float, or Decimal (bool is rejected) or
            is declared on a field type other than int, float, Decimal, their
            `Optional` forms, and disjoint `Literal | Scalar` unions with an
            int, float, or Decimal scalar arm, if
            `choices` is not a `Sequence` (a `str`, `bytes`, `bytearray`, or
            `memoryview` is rejected even though it is one), if
            `starts_with`/`ends_with` are not str,
            if `strip` is not a bool, str, or re.Pattern (a re.Pattern with
            a bytes pattern is also rejected), if `alias` is not a str, an
            ordered sequence of str, or None (bytes, bytearray, and sets are
            rejected), if `url_unquote` / `interpolate` / `finite`
            are neither a bool nor None, if `resolve_path`, `require_exists`,
            `require_file`, or `require_dir` is not a bool, if
            `resolve_relative_to` is not a str, if
            `case_sensitive` or `sensitive` is
            not a bool, if `drop_empty` or `reject_blank` is not a bool, if
            `default_factory` is not callable, if `separator` is not a str, if
            `drop_empty=True` is declared on an annotation other than
            `list[T]`, `set[T]`, `tuple[T, ...]`, or an unparameterized
            `typing.List`/`typing.Set`/`typing.Tuple` (including their
            `Optional` forms), if `reject_blank=True` is declared on a
            resolvable annotation other than `str`, `SecretStr`, their
            `Optional` forms, or aliases resolving to them, if `example` is
            neither a `str` nor `None`, or if
            `metadata` is neither a `Mapping` nor `None`, or has a non-`str` key

    Example:
        ```python
        class Config(DotEnvConfig):
            # Required field (no default)
            database_url: str = Field()

            # Required field (Pydantic-style with ellipsis)
            api_key: str = Field(...)

            # Optional with default
            debug: bool = Field(default=False)

            # With validation
            port: int = Field(default=8000, ge=1, le=65535)
            chunk_size: int = Field(default=1024, multiple_of=256)

            # Temporal bounds: the bound's value family must match the field type
            cache_ttl: timedelta = Field(default=timedelta(minutes=5), ge=timedelta(minutes=1))

            # With alias (overrides env_prefix)
            postgres_dsn: str = Field(alias="DATABASE_URL")

            # With ordered fallback aliases (rename without downtime)
            api_key: str = Field(alias=["NEW_API_KEY", "OLD_API_KEY"])

            # Author-declared public placeholder for generated docs
            # `# Example: SERVICE_URL=https://api.example.com`
            service_url: str = Field(example="https://api.example.com")

            # Mutable default with default_factory
            hosts: list[str] = Field(default_factory=list)

            # List with custom separator
            tags: list[str] = Field(default_factory=list, separator=";")

            # Collection size constraints
            allowed_ips: list[str] = Field(min_items=1, max_items=10)

            # UUID version constraint
            tenant_id: UUID = Field(uuid_version=4)

            # Choice validation
            env: str = Field(default="dev", choices=["dev", "test", "prod"])

            # Case-insensitive matching, normalized to the declared spelling
            log_level: str = Field(
                default="INFO", choices=["DEBUG", "INFO"], case_sensitive=False
            )

            # SecretStr with length constraint
            api_key: SecretStr = Field(min_length=32)

            # Strip whitespace from the raw value before coercion
            name: str = Field(strip=True)

            # Char-set and regex strip modes
            tag: str = Field(strip=",'\"")          # str.strip(chars) semantics
            key: str = Field(strip=re.compile(r"^['\"]+|['\"]+$"))  # remove every match

            # Prefix/suffix constraints
            client_key: str = Field(starts_with="sk-")
            signed_token: str = Field(ends_with=".sig")

            # Custom validator (may also transform the value)
            region: str = Field(default="us-east-1", validator=lambda v, ctx: v.lower())
        ```

    See Also:
        - [`Required`][dotenvmodel.fields.Required]: Sentinel for required fields.
        - [`FieldInfo`][dotenvmodel.fields.FieldInfo]: The class returned by `Field()`.
        - [`field_validator`][dotenvmodel.fields.field_validator]: Decorator form
          for attaching hooks by field name, with before/after modes.
    """
    return FieldInfo(
        default=default,
        default_factory=default_factory,
        alias=alias,
        description=description,
        example=example,
        metadata=metadata,
        ge=ge,
        le=le,
        gt=gt,
        lt=lt,
        multiple_of=multiple_of,
        reject_blank=reject_blank,
        min_length=min_length,
        max_length=max_length,
        regex=regex,
        starts_with=starts_with,
        ends_with=ends_with,
        strip=strip,
        choices=choices,
        case_sensitive=case_sensitive,
        validator=validator,
        min_items=min_items,
        max_items=max_items,
        uuid_version=uuid_version,
        separator=separator,
        drop_empty=drop_empty,
        url_unquote=url_unquote,
        interpolate=interpolate,
        finite=finite,
        resolve_path=resolve_path,
        require_exists=require_exists,
        require_file=require_file,
        require_dir=require_dir,
        resolve_relative_to=resolve_relative_to,
        sensitive=sensitive,
    )
