"""Close-match suggestions for misspelled environment-variable names.

Both namespace surfaces that report an unknown variable draw their spelling
hints from here: `inspect_env_vars()` / `find_unknown_env_vars()` in
`dotenvmodel.diagnostics`, and the load-time `extra_policy` scan in
`dotenvmodel._extra_policy`. Sharing one engine keeps a scan and a load from
disagreeing about which declared name a typo resembles.

This module is the bottom of the package's import graph. It imports only the
standard library, so either caller can depend on it without a cycle. It also
compares names only: no environment variable value ever reaches this code.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

# Close-match tuning, internal by design: stripping a variable's own declared
# prefix removes the shared stem that inflates `difflib`'s ratio, so callers
# never need to retune the similarity scale themselves.
_SUGGESTION_CUTOFF = 0.6
_MAX_SUGGESTIONS = 3


@dataclass(frozen=True, slots=True)
class _SuggestionPool:
    """One set of comparison keys and the suggestion targets each key stands for.

    Keys are always case-folded. A prefixed pool's keys are the suffixes left
    after a declared prefix; the unscoped pool's keys are whole target names.
    Several names can share one key (declared aliases differing only in case),
    so each key maps to the names to suggest for it, already in tie-break
    order: names declared under the same prefix first, then the unprefixed
    fallback, with declared names ahead of ignored ones inside each group and
    each subgroup ordered by name. `keys` is sorted once so every lookup passes
    the same deterministic candidate list to `difflib.get_close_matches()`
    without re-sorting it.
    """

    by_key: Mapping[str, tuple[str, ...]]
    keys: tuple[str, ...]


# One name that may be suggested: its original spelling and whether it reached
# the caller through an exact-ignore allowlist rather than a field or selector.
# The flag sorts declared names ahead of ignored ones on a shared comparison key.
type _SuggestionTarget = tuple[bool, str]


@dataclass(frozen=True, slots=True)
class _SuggestionIndex:
    """A per-call, case-folded view of the names that may be suggested.

    Attributes:
        prefixes: The tree's declared `env_prefix` values, case-folded and
            ordered longest first, so choosing a variable's own prefix never
            re-sorts them and the most specific prefix always wins. Matching
            and slicing use these folded strings only, so a prefix whose
            casefold spelling is longer than its literal spelling (`ß` -> `ss`)
            slices correctly.
        prefix_pools: One pool per folded prefix, keyed by the suffix left
            after that prefix. Each pool also carries the unprefixed names
            (names matching none of the declared `env_prefix` values), so a
            variable written with its prefix can still suggest an unprefixed
            alias, bare field, or root selector.
        unscoped_pool: Whole target names, used for a variable that matches
            no declared prefix (including a misspelled prefix).
    """

    prefixes: tuple[str, ...]
    prefix_pools: Mapping[str, _SuggestionPool]
    unscoped_pool: _SuggestionPool


def _build_suggestion_index(
    owned_prefixes: Iterable[str],
    declared_names: Iterable[str],
    ignored_names: Iterable[str] = (),
) -> _SuggestionIndex:
    """Index *declared_names* and *ignored_names* for case-folded close matches.

    Each name is filed under the suffix left after every declared prefix it
    starts with, so a suffix typo is compared against the corresponding part
    of a declared name instead of against the shared prefix stem that used to
    push unrelated names over the similarity cutoff. A name that matches none
    of the declared `env_prefix` values (such as a bare field, a root selector,
    or an absolute alias outside any declared prefix) is unprefixed, which
    keeps it eligible for prefixed variables too.

    Declared names are filed first, so a name that is both declared and
    exact-ignored keeps its declared rank and appears once.

    Args:
        owned_prefixes: The tree's declared `env_prefix` values, in any order.
        declared_names: The declared names that may be suggested, in any order.
        ignored_names: Exact-ignored names the caller opted into suggesting.

    Returns:
        The index for one call.
    """
    prefixes = tuple(
        sorted({prefix.casefold() for prefix in owned_prefixes}, key=lambda p: (-len(p), p))
    )
    scoped: dict[str, dict[str, list[_SuggestionTarget]]] = {prefix: {} for prefix in prefixes}
    unprefixed: dict[str, list[_SuggestionTarget]] = {}
    unscoped: dict[str, list[_SuggestionTarget]] = {}
    seen: set[str] = set()

    for is_ignored, names in ((False, declared_names), (True, ignored_names)):
        for name in sorted(names):
            if name in seen:
                continue
            seen.add(name)
            folded = name.casefold()
            target: _SuggestionTarget = (is_ignored, name)
            unscoped.setdefault(folded, []).append(target)
            matches_prefix = False
            for prefix in prefixes:
                if not folded.startswith(prefix):
                    continue
                matches_prefix = True
                suffix = folded[len(prefix) :]
                # An empty suffix is the prefix itself: it has nothing to compare.
                if suffix:
                    scoped[prefix].setdefault(suffix, []).append(target)
            if not matches_prefix:
                unprefixed.setdefault(folded, []).append(target)

    return _SuggestionIndex(
        prefixes=prefixes,
        prefix_pools={
            prefix: _suggestion_pool(suffixes, fallback=unprefixed)
            for prefix, suffixes in scoped.items()
        },
        unscoped_pool=_suggestion_pool(unscoped),
    )


def _suggestion_pool(
    groups: Mapping[str, list[_SuggestionTarget]],
    *,
    fallback: Mapping[str, list[_SuggestionTarget]] | None = None,
) -> _SuggestionPool:
    """Freeze one pool in the documented tie-break order.

    Same-prefix names come ahead of the unprefixed fallback, and inside each
    group declared names come ahead of exact-ignored ones, each ordered by its
    original spelling.
    """
    by_key: dict[str, tuple[str, ...]] = {}
    for key in set(groups) | set(fallback or ()):
        names = sorted(groups.get(key, ()))
        if fallback is not None:
            names.extend(sorted(fallback.get(key, ())))
        by_key[key] = tuple(name for _, name in names)
    return _SuggestionPool(by_key=by_key, keys=tuple(sorted(by_key)))


def _suggestions_for(name: str, index: _SuggestionIndex) -> tuple[str, ...]:
    """Return the declared or opted-in ignored names closest to *name*, nearest first.

    The variable is compared under its single longest declared prefix: a typo
    inside a more specific nested prefix is never retried under a shorter
    ancestor prefix, which keeps `APP_TELEMETRY_PORT` from suggesting an
    unrelated variable from another prefix. Longest-prefix stripping
    intentionally trades some cross-prefix recall (for example, a key under
    `APP_` against a field under `APP_TELEMETRY_`) for higher precision. A
    variable that matches no declared prefix — a misspelled prefix included —
    is compared by its full name against every target name, so an unscoped typo
    can still find the right spelling.
    """
    folded = name.casefold()
    prefix = _owning_prefix(folded, index.prefixes)
    if prefix is None:
        word = folded
        pool = index.unscoped_pool
    else:
        word = folded[len(prefix) :]
        if not word:
            return ()
        pool = index.prefix_pools[prefix]

    suggestions: list[str] = []
    for key in difflib.get_close_matches(
        word, pool.keys, n=_MAX_SUGGESTIONS, cutoff=_SUGGESTION_CUTOFF
    ):
        for canonical in pool.by_key[key]:
            if canonical != name and canonical not in suggestions:
                suggestions.append(canonical)
                if len(suggestions) == _MAX_SUGGESTIONS:
                    return tuple(suggestions)
    return tuple(suggestions)


def _owning_prefix(folded: str, prefixes: tuple[str, ...]) -> str | None:
    """Return the longest folded declared prefix *folded* starts with, if any."""
    return next((prefix for prefix in prefixes if folded.startswith(prefix)), None)
