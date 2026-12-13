"""Declared-member matching and the disjoint ``Literal | Scalar`` union grammar.

Two layers that belong together:

- **Member matching** — how one external string maps to the declared members of
  a ``Literal[...]`` or an ``Enum`` (``_match_enum_member``,
  ``_match_literal_members``). Plain ``bool`` coercion and every member-aware
  caller share these primitives, so "which spellings does this field accept?"
  has exactly one answer.
- **Disjoint-union analysis** — a union that puts string sentinels next to one
  scalar arm (``int | Literal["auto"]``, ``timedelta | Literal["never"] | None``)
  is unambiguous only when no external value can reach both arms. The analysis
  here is pure and side-effect free: it reuses the scalar arms' own parsers and
  performs no I/O, so class definition, coercion, and override adoption can
  share one verdict.

``resolve_literal_union()`` normalises a valid union to ``DisjointLiteralUnion``
or ``FlattenedLiteralUnion``, returns ``None`` for any annotation with no
``Literal`` arm (legacy multi-member unions keep their existing handling), and
raises :class:`InvalidLiteralUnionError` for a ``Literal``-bearing union that
cannot be loaded unambiguously.
"""

import functools
import inspect
import types
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Final, Literal, Union, cast, get_args, get_origin
from uuid import UUID

from typing_extensions import TypeForm

from dotenvmodel._casefold import canonical_spelling, casefold_collision, plain_str_members
from dotenvmodel._typing import resolve_type_aliases
from dotenvmodel.exceptions import TypeAliasResolutionError
from dotenvmodel.types import contains_sensitive_type, parse_timedelta

# Boolean spellings shared by plain ``bool`` coercion and ``Literal[True, False]``
# matching. Only the empty value differs between the two: it means ``False`` for
# a plain ``bool`` field but never selects a member inside a ``Literal``.
_BOOL_TRUE_VALUES: Final[frozenset[str]] = frozenset(("true", "1", "yes", "on", "t", "y"))
_BOOL_FALSE_VALUES: Final[frozenset[str]] = frozenset(("false", "0", "no", "off", "f", "n"))

# The scalar families a disjoint literal union may pair with its sentinel
# members. Identity membership is deliberate: ``bool`` is an ``int`` subclass
# and ``datetime`` is a ``date`` subclass, so exact-class answers keep the
# grammar and the coercion branch on the same type.
_DISJOINT_UNION_SCALARS: Final[tuple[type[Any], ...]] = (
    int,
    float,
    Decimal,
    bool,
    date,
    datetime,
    timedelta,
    UUID,
)

# Exact runtime member types a ``Literal`` may contribute to a disjoint union.
_SIMPLE_LITERAL_MEMBER_TYPES: Final[tuple[type[Any], ...]] = (str, int, bool, bytes)


@dataclass(frozen=True, slots=True)
class DisjointLiteralUnion:
    """One scalar arm plus ``Literal`` sentinels that share no external value.

    ``literal_values`` is flattened in declaration order and deduplicated by
    ``(type, value)``, so split arms (``Literal["a"] | Literal["b"]``) behave
    exactly like the combined declaration. ``optional`` records a ``None`` arm
    outside the ``Literal`` members, which is the only place ``None`` is allowed.
    """

    scalar_type: type[Any]
    literal_values: tuple[Any, ...]
    optional: bool


@dataclass(frozen=True, slots=True)
class FlattenedLiteralUnion:
    """A union made only of ``Literal`` arms, plus an optional ``None``.

    ``Literal["a"] | Literal["b"] | None`` is not a disjoint *scalar* union but
    the predicates still need its flattened members to answer questions such as
    "is this string-like?" and "is this already a declared member?".
    """

    literal_values: tuple[Any, ...]
    optional: bool


class InvalidLiteralUnionError(Exception):
    """A ``Literal``-bearing declaration that cannot be loaded unambiguously.

    Carries a diagnostic that is value-free when the declaration is sensitive.
    Callers translate it into their own error type: `TypeCoercionError` at
    load time and `TypeError` at class definition.
    """


def flatten_literal_union(field_type: TypeForm[Any]) -> FlattenedLiteralUnion | None:
    """Flatten a union whose non-``None`` arms are all ``Literal[...]``.

    Returns ``None`` for every other annotation, including a single bare
    ``Literal[...]`` (whose members are already flat) and any union with a
    non-``Literal`` arm. Aliases are expanded first; an unresolvable alias
    propagates its `TypeAliasResolutionError` to the caller.

    Args:
        field_type: The field's type annotation

    Returns:
        The flattened members and optionality, or ``None`` when *field_type* is
        not a ``Literal``-only union
    """
    partition = _partition_union(resolve_type_aliases(field_type))
    if partition is None:
        return None
    optional, literal_arms, other_arms = partition
    if other_arms:
        return None
    values = _flatten_unique(literal_arms)
    return FlattenedLiteralUnion(values, optional) if values else None


def declared_disjoint_union(field_type: TypeForm[Any]) -> DisjointLiteralUnion | None:
    """Normalise *field_type* to its disjoint literal union, or ``None``.

    Total by design: an annotation outside the grammar, and one whose aliases
    cannot be expanded, both answer "not a disjoint literal union" instead of
    raising. Callers ask this to decide how to treat a declaration or a value;
    the path that owns the declaration defect reports it with its own error
    type (``TypeError`` at class definition, ``TypeCoercionError`` at load).

    Args:
        field_type: The field's type annotation

    Returns:
        The normalised union, or ``None`` for any other annotation
    """
    try:
        union = resolve_literal_union(field_type, sensitive=False)
    except (TypeAliasResolutionError, InvalidLiteralUnionError):
        return None
    return union if isinstance(union, DisjointLiteralUnion) else None


def _analysis_cache_key(node: Any) -> Any:
    """Build an order- and exact-type-preserving cache key for an annotation.

    CPython considers ``Literal["a", "b"]`` equal to ``Literal["b", "a"]`` and
    ``Literal["a"] | Literal["b"]`` equal to ``Literal["b"] | Literal["a"]``
    with identical hashes. Encoding exact member types and argument order keeps
    distinct declaration orders in separate cache entries.
    """
    origin = get_origin(node)
    if origin is Literal:
        return (Literal, tuple((type(arg), arg) for arg in get_args(node)))
    if origin is not None:
        return (origin, tuple(_analysis_cache_key(arg) for arg in get_args(node)))
    if isinstance(node, list):
        return (list, tuple(_analysis_cache_key(arg) for arg in node))
    return (type(node), node)


def resolve_literal_union(
    field_type: TypeForm[Any],
    *,
    case_sensitive: bool = True,
    sensitive: bool,
) -> DisjointLiteralUnion | FlattenedLiteralUnion | None:
    """Normalise a ``Literal``-bearing union, or report why it cannot be one.

    Any ``types.UnionType`` / ``typing.Union`` whose arms partition into zero
    or one ``None``, one or more ``Literal`` arms, and exactly one supported
    scalar arm normalises to :class:`DisjointLiteralUnion`, independent of arm
    order. A union of ``Literal`` arms alone normalises to
    :class:`FlattenedLiteralUnion`.

    Alias expansion runs outside the bounded memoisation cache so an unresolved
    PEP 695 forward alias is never cached as a permanent failure; unhashable
    runtime annotations bypass the cache cleanly instead of raising ``TypeError``.

    Args:
        field_type: The field's type annotation (aliases are expanded here)
        case_sensitive: Whether plain-string members must be spelled exactly;
            ``False`` adds casefold-collision rejection, matching the field's
            configured matching.
        sensitive: Whether member values must be kept out of the diagnostic

    Returns:
        The normalised union, or ``None`` for an annotation with no ``Literal``
        arm — a legacy multi-member union keeps its existing handling

    Raises:
        InvalidLiteralUnionError: If a ``Literal``-bearing declaration declares
            an unsupported scalar or member, a ``None`` inside a ``Literal`` arm,
            casefold-colliding members, or two arms that accept the same runtime
            value or external spelling. Collection arguments are checked
            recursively, including for empty collections; JSON payloads and
            callable signatures are skipped.
        TypeAliasResolutionError: If an alias in the annotation cannot be
            expanded.
    """
    resolved = resolve_type_aliases(field_type)
    key = _analysis_cache_key(resolved)
    try:
        hash(key)
        hash(resolved)
    except TypeError:
        return _analyze_resolved_literal_union(
            resolved, case_sensitive=case_sensitive, sensitive=sensitive
        )
    return _analyze_resolved_literal_union_cached(key, resolved, case_sensitive, sensitive)


@functools.lru_cache(maxsize=512)
def _analyze_resolved_literal_union_cached(
    _key: Any,
    resolved: Any,
    case_sensitive: bool,
    sensitive: bool,
) -> DisjointLiteralUnion | FlattenedLiteralUnion | None:
    """Memoised wrapper for post-alias literal-union analysis."""
    return _analyze_resolved_literal_union(
        resolved, case_sensitive=case_sensitive, sensitive=sensitive
    )


def _analyze_resolved_literal_union(
    resolved: Any,
    *,
    case_sensitive: bool,
    sensitive: bool,
) -> DisjointLiteralUnion | FlattenedLiteralUnion | None:
    """Analyse an already alias-expanded annotation for ``Literal``-bearing unions."""
    partition = _partition_union(resolved)
    if partition is None:
        if get_origin(resolved) is Literal and not case_sensitive:
            # A deferred alias can expose a combined Literal only at load time;
            # apply the same collision guard as the split-union branch below.
            _reject_casefold_collisions(get_args(resolved), sensitive=sensitive)
        _validate_collection_literal_unions(
            resolved, case_sensitive=case_sensitive, sensitive=sensitive
        )
        return None
    optional, literal_arms, scalar_arms = partition
    if not literal_arms:
        if optional and len(scalar_arms) == 1:
            _analyze_resolved_literal_union(
                scalar_arms[0], case_sensitive=case_sensitive, sensitive=sensitive
            )
        return None
    if not scalar_arms:
        values = _flatten_unique(literal_arms)
        if not case_sensitive:
            _reject_casefold_collisions(values, sensitive=sensitive)
        return FlattenedLiteralUnion(values, optional) if values else None
    if len(scalar_arms) > 1:
        raise InvalidLiteralUnionError(
            "a disjoint Literal union must declare exactly one scalar arm; "
            f"found {len(scalar_arms)} non-Literal arms"
        )

    scalar_type = scalar_arms[0]
    _require_supported_scalar(scalar_type, sensitive=sensitive)
    literal_values = _flatten_unique(literal_arms)
    _validate_literal_members(literal_values)
    if not case_sensitive:
        _reject_casefold_collisions(literal_values, sensitive=sensitive)
    _reject_runtime_overlaps(scalar_type, literal_values, sensitive=sensitive)
    _reject_wire_overlaps(
        scalar_type,
        literal_values,
        case_sensitive=case_sensitive,
        sensitive=sensitive,
    )
    return DisjointLiteralUnion(scalar_type, literal_values, optional)


def _partition_union(
    node: Any,
) -> tuple[bool, list[tuple[Any, ...]], list[Any]] | None:
    """Split a union into optionality, ``Literal`` arm arguments, and other arms."""
    origin = get_origin(node)
    if origin is not types.UnionType and origin is not Union:
        return None
    optional = False
    literal_arms: list[tuple[Any, ...]] = []
    other_arms: list[Any] = []
    for arm in get_args(node):
        if arm is type(None):
            optional = True
        elif get_origin(arm) is Literal:
            literal_arms.append(get_args(arm))
        else:
            other_arms.append(arm)
    return optional, literal_arms, other_arms


def _validate_collection_literal_unions(
    field_type: Any, *, case_sensitive: bool, sensitive: bool
) -> None:
    """Validate unions nested in collection arguments, even for an empty value.

    JSON payloads and callable signatures are intentionally opaque. Legacy
    unions without a ``Literal`` arm keep their existing handling; only the
    single non-``None`` arm of an Optional is followed above.
    """
    if get_origin(field_type) not in (list, set, frozenset, tuple, dict):
        return
    for arg in get_args(field_type):
        if arg is not Ellipsis:
            _analyze_resolved_literal_union(arg, case_sensitive=case_sensitive, sensitive=sensitive)


def dedupe_literal_members(members: Iterable[Any]) -> tuple[Any, ...]:
    """Return ``Literal`` members in order, deduplicated by exact type and value.

    Split arms may repeat a member (``Literal["a", 1] | Literal[1]``), and the
    grammar's matching, runtime analysis, and describe output must all treat it
    as one declaration. Unhashable runtime members are retained for the caller's
    normal validation instead of leaking a hashing error.
    """
    values: list[Any] = []
    seen: set[tuple[type[Any], Any]] = set()
    for member in members:
        key = (type(member), member)
        try:
            if key in seen:
                continue
            seen.add(key)
        except TypeError:
            values.append(member)
            continue
        values.append(member)
    return tuple(values)


def _flatten_unique(literal_arms: Iterable[tuple[Any, ...]]) -> tuple[Any, ...]:
    """Concatenate ``Literal`` arms in declaration order, deduplicated by type and value."""
    return dedupe_literal_members(member for arm in literal_arms for member in arm)


def match_exact_members(allowed_values: tuple[Any, ...], value: Any) -> list[Any]:
    """Every declared member *value* equals with its exact runtime type.

    The one comparison that decides "is this value already one of the declared
    ``Literal`` members?" for ``Literal`` matching, override adoption,
    before-hook adoption, and runtime validation. Exact types keep ``True``
    distinct from ``1`` and an ``IntEnum`` member distinct from the plain
    ``int`` it compares equal to, so the answer never depends on Python's
    cross-type equality.

    Args:
        allowed_values: The declared members, in declaration order
        value: An already-typed value

    Returns:
        The matching members, in declaration order (empty when none match)
    """
    return [member for member in allowed_values if type(member) is type(value) and member == value]


def _require_supported_scalar(scalar_type: Any, *, sensitive: bool) -> None:
    """Reject a scalar arm the union grammar does not support.

    The allowed families are ``int``, ``float``, ``Decimal``, ``bool``,
    ``date``, ``datetime``, ``timedelta``, ``UUID``, and concrete non-sensitive
    ``Enum`` subclasses. ``str`` and ``Path`` have unconstrained wire grammars,
    and annotation-sensitive types (``SecretStr``, DSNs, sensitive enums) are
    excluded so the library's whole-type sensitivity invariant stays monotonic.

    A sensitive field never renders the rejected annotation: ``Annotated``
    metadata and a ``Json[...]`` payload can carry authored values, so the
    diagnostic names the failure without quoting them.
    """
    if any(scalar_type is allowed for allowed in _DISJOINT_UNION_SCALARS):
        return
    enum_type = _enum_class(scalar_type)
    if enum_type is not None:
        if contains_sensitive_type(enum_type):
            raise InvalidLiteralUnionError(
                "a sensitive Enum cannot be the scalar arm of a disjoint Literal union"
            )
        if enum_type.__members__:
            return
    rendered = "<type>" if sensitive else _type_name(scalar_type)
    raise InvalidLiteralUnionError(
        "the scalar arm of a disjoint Literal union must be one of int, float, Decimal, "
        "bool, date, datetime, timedelta, UUID, or a non-empty non-sensitive Enum subclass; "
        f"got {rendered}"
    )


def _validate_literal_members(values: tuple[Any, ...]) -> None:
    """Reject ``Literal`` members the union grammar cannot express unambiguously.

    Diagnostics name only member *types*: the value-free form is safe for every
    caller, including one that analyses a sensitive declaration before it knows
    whether values may be shown.
    """
    for member in values:
        if member is None:
            raise InvalidLiteralUnionError(
                "None cannot be a Literal member of a disjoint Literal union; declare "
                "Scalar | Literal[...] | None instead"
            )
        if type(member) in _SIMPLE_LITERAL_MEMBER_TYPES:
            continue
        if isinstance(member, Enum):
            if contains_sensitive_type(type(member)):
                raise InvalidLiteralUnionError(
                    "Literal members backed by a sensitive Enum cannot be part of a "
                    "disjoint Literal union"
                )
            continue
        raise InvalidLiteralUnionError(
            "Literal members of a disjoint Literal union must be str, int, bool, bytes, "
            f"or a non-sensitive Enum member; got {type(member).__name__}"
        )


def _reject_casefold_collisions(values: Sequence[Any], *, sensitive: bool) -> None:
    """Reject plain-string members a case-insensitive match cannot tell apart."""
    collision = casefold_collision(plain_str_members(values))
    if collision is None:
        return
    first, second = collision
    raise InvalidLiteralUnionError(
        f"Literal members {_member_label(first, sensitive=sensitive)} and "
        f"{_member_label(second, sensitive=sensitive)} are indistinguishable when "
        "case_sensitive=False; declare distinct spellings or keep matching case-sensitive"
    )


def _reject_runtime_overlaps(
    scalar_type: type[Any], values: Sequence[Any], *, sensitive: bool
) -> None:
    """Reject a member the scalar arm would also accept as a runtime value.

    ``isinstance`` catches the shared runtime families (``int``/``bool``,
    ``int``/``IntEnum``, an ``Enum`` member of its own enum), and the explicit
    ``float``/``Decimal`` and ``bool`` rules cover the widening and spelling
    overlaps Python's class hierarchy does not express.
    """
    for member in values:
        overlap = (
            isinstance(member, scalar_type)
            or (scalar_type in (float, Decimal) and isinstance(member, (int, bool)))
            or (scalar_type is bool and type(member) is int)
        )
        if overlap:
            raise InvalidLiteralUnionError(
                f"Literal member {_member_label(member, sensitive=sensitive)} is also a "
                f"valid {_type_name(scalar_type)} value, so the union cannot be loaded "
                "unambiguously"
            )


def _reject_wire_overlaps(
    scalar_type: type[Any],
    values: tuple[Any, ...],
    *,
    case_sensitive: bool,
    sensitive: bool,
) -> None:
    """Reject a member whose external spelling the scalar arm would also parse."""
    for member in values:
        for spelling in _wire_spellings(member):
            if _scalar_accepts_wire_spelling(scalar_type, spelling, case_sensitive=case_sensitive):
                raise InvalidLiteralUnionError(
                    f"Literal member {_member_label(member, sensitive=sensitive)} is also "
                    f"accepted by the {_type_name(scalar_type)} parser, so the union "
                    "cannot be loaded unambiguously"
                )

    # Numeric and boolean Literal matching accepts more than the canonical
    # spellings above (for example, ``"01"`` selects ``Literal[1]``). An Enum
    # scalar can declare that alternative spelling as a string value, so probe
    # its accepted spellings back through Literal matching as well.
    enum_type = _enum_class(scalar_type)
    if enum_type is not None:
        for enum_member in dict.fromkeys(enum_type.__members__.values()):
            for spelling in _wire_spellings(enum_member):
                matches = _match_literal_members(values, spelling, case_sensitive=case_sensitive)
                if matches:
                    member = matches[0]
                    raise InvalidLiteralUnionError(
                        f"Literal member {_member_label(member, sensitive=sensitive)} is also "
                        f"accepted by the {_type_name(scalar_type)} parser, so the union "
                        "cannot be loaded unambiguously"
                    )


def _wire_spellings(member: Any) -> tuple[str, ...]:
    """The external strings that select *member* through ``Literal`` matching.

    A plain ``str`` is itself, an ``int`` its decimal spelling, a ``bool`` the
    full boolean vocabulary, ``bytes`` its UTF-8 decoding (empty when the member
    has no valid UTF-8 form), and an ``Enum`` member its value with every member
    and alias name.
    """
    if type(member) is str:
        return (member,)
    if type(member) is bool:
        return tuple(_BOOL_TRUE_VALUES if member else _BOOL_FALSE_VALUES)
    if type(member) is int:
        return (str(member),)
    if type(member) is bytes:
        try:
            return (member.decode("utf-8"),)
        except UnicodeDecodeError:
            return ()
    if isinstance(member, Enum):
        enum_type = type(member)
        names = tuple(
            name for name, candidate in enum_type.__members__.items() if candidate is member
        )
        spellings = (str(member.value), *names)
        if isinstance(member.value, (bool, int, float, Decimal)):
            try:
                numeric_value = int(member.value)
                numeric_match = member.value == numeric_value and enum_type(numeric_value) is member
            except (ValueError, KeyError, TypeError, OverflowError):
                pass
            else:
                if numeric_match:
                    spellings = (*spellings, str(numeric_value))
        return tuple(dict.fromkeys(spellings))
    return ()  # pragma: no cover - members are validated before wire checks


def _scalar_accepts_wire_spelling(
    scalar_type: type[Any], spelling: str, *, case_sensitive: bool
) -> bool:
    """Whether the scalar arm's own parser accepts one external spelling.

    Case-insensitive matching widens the spellings a field accepts, so it also
    widens the ways the two arms can collide: the spelling is probed stripped
    and upper-cased, and an ``Enum`` scalar additionally collides with any of
    its values or names that casefold to the same text.
    """
    candidates = (
        (spelling,)
        if case_sensitive
        else tuple(dict.fromkeys((spelling, spelling.strip(), spelling.strip().upper())))
    )
    if any(_parser_accepts(scalar_type, candidate) for candidate in candidates):
        return True
    enum_type = _enum_class(scalar_type)
    if not case_sensitive and enum_type is not None:
        folded = spelling.casefold()
        return any(
            str(member.value).casefold() == folded or name.casefold() == folded
            for name, member in enum_type.__members__.items()
        )
    return False


def _parser_accepts(scalar_type: type[Any], spelling: str) -> bool:
    """Probe one spelling with the parser the scalar arm itself uses.

    These are the same standard-library parsers and shared helpers the coercion
    branch calls (``int``, ``float``, ``Decimal``, ISO ``date``/``datetime``,
    ``parse_timedelta``, ``UUID``, ``_match_enum_member``), so the disjointness
    verdict cannot drift from the behaviour a load actually gets.
    """
    try:
        if scalar_type is int:
            int(spelling)
        elif scalar_type is float:
            float(spelling)
        elif scalar_type is Decimal:
            Decimal(spelling)
        elif scalar_type is bool:
            return _parse_bool_value(spelling, allow_empty=False) is not None
        elif scalar_type is date:
            date.fromisoformat(spelling)
        elif scalar_type is datetime:
            datetime.fromisoformat(spelling)
        elif scalar_type is timedelta:
            parse_timedelta(spelling)
        elif scalar_type is UUID:
            UUID(spelling)
        elif (enum_type := _enum_class(scalar_type)) is not None:
            return _match_enum_member(enum_type, spelling) is not None
        else:
            raise AssertionError(f"unsupported scalar type: {scalar_type!r}")  # pragma: no cover
    except (ValueError, TypeError, ArithmeticError):
        # Every parser reports a rejected spelling as an exception. Catching the
        # families above keeps a malformed spelling a clean "no overlap" answer.
        return False
    return True


def _enum_class(node: Any) -> type[Enum] | None:
    """*node* narrowed to an ``Enum`` class, or ``None`` for anything else."""
    if inspect.isclass(node) and issubclass(node, Enum):
        return cast("type[Enum]", node)
    return None


def _member_label(member: Any, *, sensitive: bool) -> str:
    """Render a literal member for a diagnostic, never leaking a sensitive value."""
    return "<literal>" if sensitive else repr(member)


def _type_name(node: Any) -> str:
    """Render a type or typing form for a diagnostic without echoing member values."""
    return getattr(node, "__name__", None) or str(node)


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
