"""Casefolded matching for ``Field(case_sensitive=False)`` member lists.

One place decides what a case-insensitive match means for the plain-``str``
members of a ``Literal[...]`` or ``choices`` declaration: members compare via
``str.casefold()`` (Unicode case-insensitive comparison, so ``"STRASSE"``
matches ``"Straße"``), a match returns the canonical declared spelling rather
than the caller's text, and a declaration whose members collide under
casefolding is rejected instead of being resolved by declaration order.
"""

from collections.abc import Iterable, Sequence

__all__ = [
    "canonical_spelling",
    "casefold_collision",
    "casefold_collision_indices",
    "plain_str_members",
]


def plain_str_members(values: Iterable[object]) -> tuple[str, ...]:
    """Return the plain-``str`` entries of a declared member list, in order.

    Exact ``type(...) is str`` membership is deliberate: ``Enum`` members,
    ``SecretStr``/DSN wrappers, and ``str`` subclasses carry their own matching
    rules elsewhere and must not be folded into plain-string comparison.

    Args:
        values: The declared member values, in declaration order

    Returns:
        The plain-string members, in declaration order
    """
    return tuple(value for value in values if type(value) is str)


def casefold_collision(members: Sequence[str]) -> tuple[str, str] | None:
    """Return the first pair of members that are indistinguishable when casefolded.

    Two members collide when their ``casefold()`` spellings are equal
    (``"Dev"``/``"dev"``, or ``"Straße"``/``"STRASSE"``). A case-insensitive
    match could never tell them apart, so a canonical spelling would depend on
    declaration order; the caller rejects the declaration instead.

    Args:
        members: Plain-string members, in declaration order

    Returns:
        The first colliding pair in declaration order, or ``None``
    """
    seen: dict[str, str] = {}
    for member in members:
        folded = member.casefold()
        if folded in seen:
            return seen[folded], member
        seen[folded] = member
    return None


def casefold_collision_indices(values: Sequence[object]) -> tuple[int, int] | None:
    """Return the first pair of indices whose plain-``str`` items collide under casefold.

    Inspects only exact ``str`` entries (matching ``plain_str_members``) while
    reporting their positions in *values*, so construction-time checks that run
    before a field's type annotation is known can report collisions without
    interpolating values that may belong to a sensitive field type.

    Args:
        values: Declared entries, in declaration order

    Returns:
        The first colliding ``(first_index, second_index)`` pair, or ``None``
    """
    seen: dict[str, int] = {}
    for index, value in enumerate(values):
        if type(value) is not str:
            continue
        folded = value.casefold()
        if folded in seen:
            return seen[folded], index
        seen[folded] = index
    return None


def canonical_spelling(members: Sequence[str], value: str) -> str | None:
    """Return the declared member *value* matches case-insensitively.

    Args:
        members: Plain-string members, in declaration order
        value: The external string to match

    Returns:
        The canonical declared spelling, so callers normalize to what the
        declaration says rather than keeping the caller's casing; ``None``
        when no member matches
    """
    folded = value.casefold()
    for member in members:
        if member.casefold() == folded:
            return member
    return None
