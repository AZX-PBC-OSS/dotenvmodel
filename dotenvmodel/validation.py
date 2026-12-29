"""Field validation logic for dotenvmodel."""

import math
import operator
from collections import Counter, OrderedDict
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final
from uuid import UUID

from typing_extensions import TypeForm

from dotenvmodel._casefold import canonical_spelling, plain_str_members
from dotenvmodel._constants import SENSITIVE_MASK
from dotenvmodel.coercion import is_disjoint_union_literal_value
from dotenvmodel.exceptions import ConstraintViolationError
from dotenvmodel.fields import BoundValue, FieldInfo, MultipleOfValue, _format_bound
from dotenvmodel.types import (
    SecretStr,
    _is_blank_string,
    _redact_choice_value,
    is_field_sensitive,
    is_sensitive_value,
)


def _reported_value(
    value: Any,
    field_info: FieldInfo,
    *,
    sensitive: bool,
    field_type: TypeForm[Any] | None = None,
) -> Any:
    """Return the value to expose in a raised error.

    ``SecretStr``/``BaseDsn`` values mask themselves on ``repr``, so they are
    reported as-is. A sensitive field whose value would otherwise render
    verbatim is reported as the shared mask instead: the plaintext is never
    placed in the exception, so nothing can leak through its message or
    ``__cause__``/``__context__`` chain.

    ``sensitive`` carries the caller's declared-type decision (a collection of
    ``SecretStr``/DSN values is sensitive without ``Field(sensitive=True)``),
    and is combined via ``is_field_sensitive`` with the field's own flag and
    ``field_type`` so every constraint path masks for the same reasons.

    Invariant: every ``error_msg`` raised in this module is built from the
    constraint parameters and scalar metadata (length or UUID version) and
    never embeds the field's value, because ``DotEnvConfig._process_field``
    forwards it verbatim for an unresolved ``${VAR}`` template default.
    """
    if is_field_sensitive(
        sensitive=field_info.sensitive or sensitive, field_type=field_type
    ) and not is_sensitive_value(value):
        return SENSITIVE_MASK
    return value


def validate_field(
    field_name: str,
    value: Any,
    field_info: FieldInfo,
    env_var_name: str,
    *,
    sensitive: bool = False,
    field_type: TypeForm[Any] | None = None,
) -> None:
    """Validate a field value against its constraints.

    When to use:
        - Called automatically by `DotEnvConfig.load()` after type coercion
        - Call directly if you need to validate a value outside of config loading

    Validates:
        - Finiteness: when the field's effective `finite` is true, `float` and
          `Decimal` values must not be `NaN` or a signed infinity
        - Bound constraints: `ge`, `le`, `gt`, `lt` for int, float, Decimal,
          timedelta, datetime, and date fields; a bounded numeric value must
          also be finite
        - Exact divisibility: `multiple_of` for numeric fields; a value
          constrained to a step must be finite
        - String constraints: `reject_blank`, `min_length`, `max_length`, `regex` (for str, SecretStr)
        - Choice validation: `choices` (for any type)
        - Collection size: `min_items`, `max_items` (for list, set, tuple, dict)
        - UUID version: `uuid_version` (for UUID)

    A value that is one of a `Literal | Scalar` union's declared sentinel
    members skips every check above that describes a runtime value shape
    (`finite`, bounds, string constraints, collection size, `uuid_version`): a
    sentinel is a declared constant, not a value those constraints describe.
    `choices` is still enforced for both arms, and any value that is not a
    declared sentinel — including a wrong-type default — runs the full scalar
    validation, so a mismatched default still runs every declared scalar
    constraint rather than bypassing them.

    Args:
        field_name: Name of the field being validated (for error messages)
        value: Value to validate (already type-coerced)
        field_info: Field metadata containing validation constraints
        env_var_name: Name of the environment variable (for error messages)
        sensitive: Whether the declared field type holds secret values, as
            decided by `dotenvmodel.types.is_field_sensitive`. The
            reported value is masked when the field is sensitive either by
            declaration or by `Field(sensitive=True)`.
        field_type: Optional declared type annotation of the field, used for
            sensitivity detection and DSN/collection choice redaction in
            raised `ConstraintViolationError` messages.

    Raises:
        TypeError: If `sensitive` is not a `bool`.
        ConstraintViolationError: If any constraint is violated

    See Also:
        - [`FieldInfo`][dotenvmodel.fields.FieldInfo]: Contains all constraint definitions.
        - [`ConstraintViolationError`][dotenvmodel.exceptions.ConstraintViolationError]: Exception on failure.
    """
    if not isinstance(sensitive, bool):
        raise TypeError(f"sensitive must be bool, got {type(sensitive).__name__}")

    # Skip validation for None values (handled by type coercion)
    if value is None:
        return

    reported = _reported_value(value, field_info, sensitive=sensitive, field_type=field_type)

    # A declared sentinel of a ``Literal | Scalar`` union is a constant the
    # author wrote, not a value of the scalar arm's shape: a numeric or string
    # constraint describes the arm, and applying it to the sentinel would
    # reject the declaration itself. Any other value takes the full path.
    if field_type is None or not is_disjoint_union_literal_value(value, field_type):
        _validate_typed_constraints(field_name, value, field_info, env_var_name, reported)

    # Choice validation (works for any type, and for both union arms)
    if field_info.choices is not None:
        _validate_choices(
            field_name,
            value,
            field_info,
            env_var_name,
            report_value=reported,
            sensitive=sensitive,
            field_type=field_type,
        )


def _validate_typed_constraints(
    field_name: str,
    value: Any,
    field_info: FieldInfo,
    env_var_name: str,
    report_value: object,
) -> None:
    """Validate the constraints that describe the value's own runtime shape.

    Finiteness and bounds describe a numeric or temporal value, length/regex
    constraints describe a string, and collection size and `uuid_version`
    describe those shapes. `validate_field` runs this only for a value that is
    not a declared sentinel of the field's `Literal | Scalar` union; `choices`
    is checked separately so it applies to both arms.

    Args:
        field_name: Name of the field being validated (for error messages)
        value: Value to validate (already type-coerced)
        field_info: Field metadata containing validation constraints
        env_var_name: Name of the environment variable (for error messages)
        report_value: The value to expose in a raised error
    """
    # Finiteness policy (class allow_non_finite / Field(finite=...)) applies
    # independently of any declared bound; the bound path below enforces it
    # again for a bounded numeric field so 1.x behaviour is unchanged.
    _validate_finite(field_name, value, field_info, env_var_name, report_value=report_value)

    # Bound validation (ge, le, gt, lt) runs for every value: a numeric value
    # is also checked for finiteness, and a value whose type contradicts the
    # declared bounds fails closed instead of silently skipping them.
    _validate_bounds(field_name, value, field_info, env_var_name, report_value=report_value)

    # Exact divisibility runs after the bounds so a value that is already
    # non-finite is reported once, as the same finiteness violation.
    _validate_multiple_of(field_name, value, field_info, env_var_name, report_value=report_value)

    # String validation (including SecretStr)
    if isinstance(value, str):
        _validate_string(field_name, value, field_info, env_var_name, report_value=report_value)
    elif isinstance(value, SecretStr):
        # Check the plaintext for length/regex, but report the masked SecretStr.
        # No plaintext-bearing exception is ever constructed, so nothing can
        # leak via the exception chain (__cause__/__context__).
        _validate_string(
            field_name,
            value.get_secret_value(),
            field_info,
            env_var_name,
            report_value=report_value,
        )

    # Collection size validation (for list, set, tuple, dict)
    if isinstance(value, (list, set, tuple, dict)):
        _validate_collection_size(
            field_name, value, field_info, env_var_name, report_value=report_value
        )

    # UUID version validation
    if isinstance(value, UUID):
        _validate_uuid_version(
            field_name, value, field_info, env_var_name, report_value=report_value
        )


def _is_non_finite(value: int | float | Decimal) -> bool:
    """True for NaN or a signed infinity.

    ``Decimal.is_finite()`` is the only safe check for a ``Decimal``:
    ``math.isnan`` raises on a signaling NaN and the ``Decimal`` comparison
    operators raise ``InvalidOperation``. ``bool`` and ``int`` values cannot
    be non-finite.
    """
    if isinstance(value, Decimal):
        return not value.is_finite()
    if isinstance(value, float):
        return not math.isfinite(value)
    return False


def _validate_finite(
    field_name: str,
    value: Any,
    field_info: FieldInfo,
    env_var_name: str,
    report_value: object | None = None,
) -> None:
    """Reject `NaN`/`+inf`/`-inf` when the field's effective finiteness requires it.

    Applies to any `float` or `Decimal` value, whether or not the field declares
    a bound. `int` values and every non-numeric value cannot be non-finite, so
    they pass. An unresolved `finite` (a `FieldInfo` inspected outside a
    section load) imposes no policy; the class-level default permits non-finite
    values.

    ``report_value`` (when given) is what appears in a raised error, so a
    sensitive field's plaintext never enters the exception.
    """
    if not field_info.finite or not _is_non_finite(value):
        return
    raise ConstraintViolationError(
        field_name=field_name,
        value=value if report_value is None else report_value,
        constraint="finite",
        error_msg="Value must be finite",
        env_var_name=env_var_name,
    )


def _validate_bounds(
    field_name: str,
    value: Any,
    field_info: FieldInfo,
    env_var_name: str,
    report_value: object | None = None,
) -> None:
    """Validate the ge/le/gt/lt bounds for a numeric or temporal value.

    A field carrying a bound must hold a finite value. NaN compares false
    against every bound, so without this check it silently satisfies all of
    them; infinity can satisfy ``ge``/``gt`` while being no real quantity.
    Only numeric values can be non-finite. This check is independent of the
    finiteness policy: a bounded numeric field always requires a finite value.

    Every declared bound shares the value's family (the metaclass refuses a
    cross-family declaration), so the comparisons are well defined. The two
    exceptions are reported as constraint violations rather than raw
    ``TypeError``: a naive and a timezone-aware ``datetime`` cannot be
    compared, and a value whose type contradicts the declared field type
    cannot be ordered against its bounds.

    ``report_value`` (when given) is what appears in a raised error, so a
    sensitive field's plaintext never enters the exception.
    """
    reported = value if report_value is None else report_value
    bounds = (
        ("ge", field_info.ge),
        ("le", field_info.le),
        ("gt", field_info.gt),
        ("lt", field_info.lt),
    )
    bounded = any(bound is not None for _, bound in bounds)
    if bounded and _is_non_finite(value):
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint="finite",
            error_msg="Value must be finite when a numeric constraint is set",
            env_var_name=env_var_name,
        )

    if isinstance(value, datetime):
        _reject_mixed_datetime_awareness(field_name, value, bounds, env_var_name, reported)

    try:
        violation = _first_bound_violation(value, field_info)
    except TypeError as e:
        # Only a value whose type contradicts the declared field type reaches
        # this — for example a literal default of the wrong type on a bounded
        # temporal field. It is a declaration defect, but it must surface as
        # this library's error, never a raw TypeError from the comparison.
        first_bound = next(bound for _, bound in bounds if bound is not None)
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint="bounds",
            error_msg=(
                f"A value of type {type(value).__name__} cannot be compared with the "
                f"declared bounds of type {type(first_bound).__name__}; "
                "check the field's default against its declared type"
            ),
            env_var_name=env_var_name,
        ) from e

    if violation is not None:
        constraint_name, bound, wording = violation
        formatted = _format_bound(bound)
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"{constraint_name}={formatted}",
            error_msg=f"Value must be {wording} {formatted}",
            env_var_name=env_var_name,
        )


def _first_bound_violation(value: Any, field_info: FieldInfo) -> tuple[str, BoundValue, str] | None:
    """The first declared bound *value* violates, as (name, bound, wording).

    Every declared bound shares the value's family (a cross-family declaration
    is rejected at class definition), so the comparisons are well defined.
    The checker sees the union of families, which has no common ordering, so
    ``operator`` states each comparison without narrowing first.
    """
    if field_info.ge is not None and operator.lt(value, field_info.ge):
        return ("ge", field_info.ge, "greater than or equal to")
    if field_info.le is not None and operator.gt(value, field_info.le):
        return ("le", field_info.le, "less than or equal to")
    if field_info.gt is not None and operator.le(value, field_info.gt):
        return ("gt", field_info.gt, "greater than")
    if field_info.lt is not None and operator.ge(value, field_info.lt):
        return ("lt", field_info.lt, "less than")
    return None


def _reject_mixed_datetime_awareness(
    field_name: str,
    value: datetime,
    bounds: tuple[tuple[str, BoundValue | None], ...],
    env_var_name: str,
    reported: object,
) -> None:
    """Raise when a naive value meets an aware datetime bound (or the reverse).

    The two cannot be compared: the comparison raises ``TypeError`` at the
    bound itself. Report it as this library's constraint error naming both
    sides, so the operator can tell which value and which bound disagree.
    """
    value_kind = "naive" if value.utcoffset() is None else "timezone-aware"
    for constraint_name, bound in bounds:
        if not isinstance(bound, datetime):
            continue
        bound_kind = "naive" if bound.utcoffset() is None else "timezone-aware"
        if bound_kind == value_kind:
            continue
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"{constraint_name}={_format_bound(bound)}",
            error_msg=(
                f"A {value_kind} datetime cannot be compared with the "
                f"{bound_kind} {constraint_name} bound"
            ),
            env_var_name=env_var_name,
        )


# Decimal digits folded per step. 10**9 fits comfortably in one CPython digit
# limb (base 2**30), so a value's digits are never built into one enormous int:
# the fold keeps every intermediate bounded, immune to
# ``sys.int_max_str_digits`` and to any ambient ``decimal.localcontext()``
# precision or traps.
_DIGITS_PER_CHUNK: Final = 9
_CHUNK_BASE: Final = 10**_DIGITS_PER_CHUNK


def _as_exact_decimal(value: MultipleOfValue) -> Decimal:
    """Return *value* as the exact decimal it denotes.

    A finite ``float`` converts through ``Decimal(str(value))``: ``str`` is the
    shortest spelling that round-trips, so ``0.3`` becomes ``Decimal("0.3")``
    and is a multiple of ``Decimal("0.1")``. ``Decimal(float)`` would instead
    capture the binary approximation, and ``Decimal.from_float`` the same. The
    conversion performs no arithmetic, so the ambient decimal context cannot
    round or signal.
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(value)


def _significant_digits(value: Decimal) -> tuple[tuple[int, ...], int]:
    """The digits and exponent of ``|value|`` with trailing zeros removed.

    ``as_tuple()`` exposes the exact base-10 representation without arithmetic
    or context rounding. Folding trailing zeros into the exponent gives
    ``|value| == digits * 10**exponent`` with a nonzero last digit, so the
    divisibility test compares only the parts that decide integrality and never
    allocates ``10**exponent``.
    """
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        # ``as_tuple()`` spells the exponent of NaN and infinity as a string
        # sentinel. The loader rejects those before any divisibility check, so
        # reaching this branch means a caller bypassed the public path.
        raise ValueError("an exact divisibility check requires a finite value")
    significant = len(digits)
    while significant and digits[significant - 1] == 0:
        significant -= 1
    return digits[:significant], exponent + (len(digits) - significant)


def _fold_digit_chunks(digits: tuple[int, ...], modulus: int | None = None) -> int:
    """Fold decimal *digits* into an int, reducing modulo *modulus* if given.

    Nine digits are folded per big-integer operation, never through
    ``int(str(...))`` (bounded by ``sys.int_max_str_digits``). Without a modulus
    this materializes the declared step. With a modulus every intermediate stays
    below ``modulus * 10**9``, so an attacker-supplied value costs linear work in
    the digit count without being materialized as one enormous integer.
    """
    total = 0
    chunk = 0
    chunk_length = 0
    for digit in digits:
        chunk = chunk * 10 + digit
        chunk_length += 1
        if chunk_length == _DIGITS_PER_CHUNK:
            total = total * _CHUNK_BASE + chunk
            if modulus is not None:
                total %= modulus
            chunk = 0
            chunk_length = 0
    if chunk_length:
        total = total * 10**chunk_length + chunk
        if modulus is not None:
            total %= modulus
    return total


def _is_multiple_of(value: MultipleOfValue, step: MultipleOfValue) -> bool:
    """True when *value* is an exact integer multiple of *step*.

    Integrality is decided on the exact decimal representations, never on
    ``value / step`` or ``float`` arithmetic: ``0.3`` is a multiple of ``0.1``
    because both convert from their shortest decimal spelling, while
    ``0.30000000000000004`` is not. ``0`` is a multiple of every positive step.

    With ``|value| = m * 10**p`` and ``|step| = n * 10**q`` (m and n stripped of
    trailing zeros), value is a multiple exactly when ``p >= q`` and ``n``
    divides ``m * 10**(p - q)``. That shift is evaluated with modular
    exponentiation, so an extreme exponent such as ``Decimal("1e10000000")``
    costs no ``10**d`` allocation.
    """
    if isinstance(value, int) and isinstance(step, int):
        return value % step == 0
    if value == 0:
        return True
    value_digits, value_exponent = _significant_digits(_as_exact_decimal(value))
    step_digits, step_exponent = _significant_digits(_as_exact_decimal(step))
    shift = value_exponent - step_exponent
    if shift < 0:
        # The denominator retains a positive power of ten. Since m has no
        # trailing zero, it cannot cancel that factor, so no integer multiple
        # exists (even when |value| is larger than one step).
        return False
    modulus = _fold_digit_chunks(step_digits)
    remainder = _fold_digit_chunks(value_digits, modulus)
    return (remainder * pow(10, shift, modulus)) % modulus == 0


def _validate_multiple_of(
    field_name: str,
    value: Any,
    field_info: FieldInfo,
    env_var_name: str,
    report_value: object | None = None,
) -> None:
    """Validate the declared ``multiple_of`` step against *value*.

    A value constrained to a step must be a real, finite number: ``NaN`` and
    ``±inf`` cannot be divided, and a wrong-typed value (including ``bool``,
    which Python classes as an ``int``) is a declaration or override defect
    that fails closed instead of silently skipping the check. ``report_value``
    (when given) is what appears in a raised error, so a sensitive field's
    plaintext never enters the exception.
    """
    step = field_info.multiple_of
    if step is None:
        return
    reported = value if report_value is None else report_value
    formatted = _format_bound(step)
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"multiple_of={formatted}",
            error_msg=(
                f"A value of type {type(value).__name__} cannot be checked against "
                f"multiple_of={formatted}; the constraint applies only to int, "
                "float, and Decimal values"
            ),
            env_var_name=env_var_name,
        )
    if _is_non_finite(value):
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint="finite",
            error_msg="Value must be finite when a multiple_of constraint is set",
            env_var_name=env_var_name,
        )
    if not _is_multiple_of(value, step):
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"multiple_of={formatted}",
            error_msg=f"Value must be a multiple of {formatted}",
            env_var_name=env_var_name,
        )


def _validate_string(
    field_name: str,
    value: str,
    field_info: FieldInfo,
    env_var_name: str,
    report_value: object | None = None,
) -> None:
    """Validate string constraints (reject_blank, min_length, max_length, regex, starts_with, ends_with).

    ``value`` is the plaintext used for the checks; ``report_value`` (when given,
    e.g. the masking ``SecretStr`` wrapper) is what appears in any raised error,
    so the plaintext never enters an exception.
    """
    reported = value if report_value is None else report_value

    # Runs first because a blank value cannot satisfy any other string
    # constraint meaningfully: reporting min_length for " " * 16 would suggest
    # adding characters rather than supplying a real value.
    if field_info.reject_blank and _is_blank_string(value):
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint="reject_blank=True",
            error_msg="String must not be empty or whitespace-only",
            env_var_name=env_var_name,
        )

    if field_info.min_length is not None and len(value) < field_info.min_length:
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"min_length={field_info.min_length}",
            error_msg=f"String must be at least {field_info.min_length} characters long",
            env_var_name=env_var_name,
        )

    if field_info.max_length is not None and len(value) > field_info.max_length:
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"max_length={field_info.max_length}",
            error_msg=f"String must be at most {field_info.max_length} characters long",
            env_var_name=env_var_name,
        )

    if (
        field_info.regex is not None
        and field_info._compiled_regex is not None
        and not field_info._compiled_regex.match(value)
    ):
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"regex={field_info.regex!r}",
            error_msg=f"String must match pattern: {field_info.regex}",
            env_var_name=env_var_name,
        )

    if field_info.starts_with is not None and not value.startswith(field_info.starts_with):
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"starts_with={field_info.starts_with!r}",
            error_msg=f"String must start with: {field_info.starts_with}",
            env_var_name=env_var_name,
        )

    if field_info.ends_with is not None and not value.endswith(field_info.ends_with):
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"ends_with={field_info.ends_with!r}",
            error_msg=f"String must end with: {field_info.ends_with}",
            env_var_name=env_var_name,
        )


# Maximum container nesting traversed for choice comparison. A deeper subtree
# is represented by an identity-only marker so comparison fails closed instead
# of recursing into Python container equality and raising RecursionError.
_MAX_CHOICE_NESTING: Final = 128

_CONTAINER_TYPES = (Mapping, list, tuple, set, frozenset)


class _UnwrapFrame:
    """One container being normalized bottom-up by ``_unwrap_secret``."""

    __slots__ = ("children", "depth", "node", "results")
    node: Any
    depth: int
    children: list[Any]
    results: list[Any]

    def __init__(self, node: Any, depth: int, children: list[Any]) -> None:
        self.node = node
        self.depth = depth
        self.children = children
        self.results = []


def _unwrap_children(value: Any) -> list[Any]:
    """Return the child values of a supported container in visit order."""
    if isinstance(value, Mapping):
        children: list[Any] = []
        for key, item in value.items():
            children.append(key)
            children.append(item)
        return children
    return list(value)


def _build_unwrapped(frame: _UnwrapFrame) -> Any:
    """Reassemble *frame* from its normalized children, preserving container kinds."""
    value = frame.node
    results = frame.results
    if isinstance(value, Mapping):
        original_items = list(value.items())
        normalized_items = [
            (results[index * 2], results[index * 2 + 1]) for index in range(len(original_items))
        ]
        if all(
            normalized_key is key and normalized_item is item
            for (normalized_key, normalized_item), (key, item) in zip(
                normalized_items, original_items, strict=True
            )
        ):
            return value
        normalized = dict(normalized_items)
        if len(normalized) == len(normalized_items):
            if isinstance(value, OrderedDict):
                return type(value)(normalized_items)
            return normalized
        key_counts = Counter(key for key, _ in normalized_items)
        collision_safe_items = [
            (
                key if key_counts[normalized_key] > 1 else normalized_key,
                normalized_item,
            )
            for (normalized_key, normalized_item), (key, _) in zip(
                normalized_items, original_items, strict=True
            )
        ]
        if isinstance(value, OrderedDict):
            return type(value)(collision_safe_items)
        return dict(collision_safe_items)
    if isinstance(value, list):
        if all(new is old for new, old in zip(results, value, strict=True)):
            return value
        return results
    if isinstance(value, tuple):
        normalized_tuple = tuple(results)
        if all(new is old for new, old in zip(normalized_tuple, value, strict=True)):
            return value
        return normalized_tuple
    original_items = list(value)
    if all(new is old for new, old in zip(results, original_items, strict=True)):
        return value
    normalized_set = type(value)(results)
    if len(normalized_set) == len(original_items):
        return normalized_set
    member_counts = Counter(results)
    return type(value)(
        original if member_counts[new] > 1 else new
        for new, original in zip(results, original_items, strict=True)
    )


def _unwrap_secret(value: Any) -> Any:
    """Iteratively replace ``SecretStr`` wrappers with their plaintext.

    A loaded collection holds ``SecretStr`` members while its declared
    ``choices`` usually holds the plain strings the author wrote, so comparison
    must cross the wrapper at any nesting depth. Containers without wrappers
    are returned unchanged. Unwrapping preserves built-in sequence and set
    types and ``OrderedDict``; other mappings with wrappers compare as plain
    dicts. Colliding mapping keys or set members keep their original wrappers
    so normalization cannot drop an entry; unaffected entries still unwrap.

    Traversal is iterative and memoized, so shared references keep their
    identity and cycles cannot recurse. A back edge or a subtree beyond the
    comparison depth bound becomes a fresh identity-only marker; two such
    markers never compare equal, so cyclic and over-deep values fail closed as
    non-matches through the choice validation and reconciliation error paths.
    """
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if not isinstance(value, _CONTAINER_TYPES):
        return value

    memo: dict[int, Any] = {}
    active: set[int] = set()
    stack: list[_UnwrapFrame] = []
    incoming: Any = value
    incoming_depth = 1

    while True:
        if isinstance(incoming, SecretStr):
            result: Any = incoming.get_secret_value()
        elif not isinstance(incoming, _CONTAINER_TYPES):
            result = incoming
        elif incoming_depth > _MAX_CHOICE_NESTING or id(incoming) in active:
            result = object()
        elif id(incoming) in memo:
            result = memo[id(incoming)]
        else:
            children = _unwrap_children(incoming)
            if children:
                frame = _UnwrapFrame(incoming, incoming_depth, children)
                active.add(id(incoming))
                stack.append(frame)
                incoming = children[0]
                incoming_depth += 1
                continue
            result = incoming
        while stack:
            parent = stack[-1]
            parent.results.append(result)
            if len(parent.results) < len(parent.children):
                incoming = parent.children[len(parent.results)]
                incoming_depth = parent.depth + 1
                break
            stack.pop()
            active.remove(id(parent.node))
            result = _build_unwrapped(parent)
            memo[id(parent.node)] = result
        else:
            return result


def _matches_choice(value: Any, choice: Any) -> bool:
    """Compare a value with one allowed choice using list-membership semantics.

    Identity succeeds without calling ``==`` and the allowed choice is the
    left operand, matching ``value in choices``. A ``Decimal`` signaling NaN
    otherwise raises ``decimal.InvalidOperation`` on ``==``; that signal means
    "not a choice" rather than escaping the validation pipeline. A custom
    equality that exceeds the interpreter recursion limit also means "not a
    choice" rather than leaking ``RecursionError``.
    """
    if value is choice:
        return True
    try:
        return bool(choice == value)
    except InvalidOperation:
        return False
    except RecursionError:
        return False


def _validate_choices(
    field_name: str,
    value: Any,
    field_info: FieldInfo,
    env_var_name: str,
    report_value: object | None = None,
    *,
    sensitive: bool = False,
    field_type: TypeForm[Any] | None = None,
) -> None:
    """Validate that value is in allowed choices.

    Comparison unwraps secrets recursively on both sides: a ``SecretStr``
    never compares equal to a plain string, so the value and each choice are
    reduced to their plaintext at every nesting depth before comparing. With
    ``case_sensitive=False``, string values and exact plain-``str`` choices
    also compare through ``str.casefold()``.
    Loading normally canonicalizes first; this comparison also lets an exact
    Literal member satisfy differently cased choices without being re-spelled
    outside its declared type. The error reports ``report_value`` (the original
    value by default), whose ``repr`` masks any secret, and redacts declared
    choices via ``_redact_choice_value`` so ``sensitive=True`` choices, DSN
    passwords, and sensitive collections never leak through ``constraint`` or
    ``error_msg``.
    """
    reported = value if report_value is None else report_value
    choices = field_info.choices
    if choices is None:
        return
    normalized_value = _unwrap_secret(value)
    if any(_matches_choice(normalized_value, _unwrap_secret(choice)) for choice in choices) or (
        not field_info.case_sensitive
        and isinstance(value, str)
        and canonical_spelling(plain_str_members(choices), value) is not None
    ):
        return
    redacted_choices = [
        _redact_choice_value(
            choice,
            sensitive=field_info.sensitive,
            field_type=field_type,
            type_sensitive=sensitive,
            mask_plain_type_sensitive=False,
        )
        for choice in choices
    ]
    try:
        rendered_choices = repr(redacted_choices)
    except RecursionError:
        # ``repr`` recurses for a deeply nested acyclic choice. Fall back to a
        # count-only placeholder so formatting the established violation cannot
        # raise RecursionError or expose any entry.
        rendered_choices = f"<{len(redacted_choices)} choices>"
    raise ConstraintViolationError(
        field_name=field_name,
        value=reported,
        constraint=f"choices={rendered_choices}",
        error_msg=f"Value must be one of: {rendered_choices}",
        env_var_name=env_var_name,
    )


def _validate_collection_size(
    field_name: str,
    value: list[Any] | set[Any] | tuple[Any, ...] | dict[Any, Any],
    field_info: FieldInfo,
    env_var_name: str,
    report_value: object | None = None,
) -> None:
    """Validate collection size constraints (min_items, max_items)."""
    reported = value if report_value is None else report_value
    collection_size = len(value)

    if field_info.min_items is not None and collection_size < field_info.min_items:
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"min_items={field_info.min_items}",
            error_msg=f"Collection must have at least {field_info.min_items} items (got {collection_size})",
            env_var_name=env_var_name,
        )

    if field_info.max_items is not None and collection_size > field_info.max_items:
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"max_items={field_info.max_items}",
            error_msg=f"Collection must have at most {field_info.max_items} items (got {collection_size})",
            env_var_name=env_var_name,
        )


def _validate_uuid_version(
    field_name: str,
    value: UUID,
    field_info: FieldInfo,
    env_var_name: str,
    report_value: object | None = None,
) -> None:
    """Validate UUID version constraint."""
    reported = value if report_value is None else report_value
    if field_info.uuid_version is not None and value.version != field_info.uuid_version:
        raise ConstraintViolationError(
            field_name=field_name,
            value=reported,
            constraint=f"uuid_version={field_info.uuid_version}",
            error_msg=f"UUID must be version {field_info.uuid_version} (got version {value.version})",
            env_var_name=env_var_name,
        )
