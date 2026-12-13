"""Root-level `extra_policy` enforcement over a load's candidate keys.

A load's root class decides what happens to environment and dotfile keys no
field in its tree recognises: ``warn`` logs one names-only diagnostic,
``forbid`` adds an `UnknownFieldError` per key to the load's collected errors,
and ``ignore`` skips the scan entirely. This module owns that scan:

- `_unknown_env_var_names()` gathers the keys in scope and delegates
  classification to `_schema.filter_unknown_env_vars()`, the same engine every
  other namespace inspection uses.
- `_check_unknown_env_vars()` applies the root class's policy once per load,
  adding the declared names closest to each unknown key so a typo is reported
  with its likely spelling. The match index is built only when a load actually
  found an unknown key.
- `_check_strict_policy_scope()` builds the tree schema a strict load reuses
  and rejects an unscoped process-environment scan before any dotfile I/O.

`DotEnvConfig` is imported only under ``TYPE_CHECKING``; this module never
imports `dotenvmodel.config` at runtime.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Literal

from dotenvmodel._constants import LOGGER_NAME
from dotenvmodel._schema import (
    ConfigEnvSchema,
    env_schema,
    filter_unknown_env_vars,
    real_environ_keys,
    validate_strict_policy_scope,
)
from dotenvmodel._suggestions import _build_suggestion_index, _suggestions_for
from dotenvmodel.exceptions import TypeAliasResolutionError, UnknownFieldError, ValidationError
from dotenvmodel.loading import DotenvLayer

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig

logger = logging.getLogger(LOGGER_NAME)


def _unknown_env_var_names(
    schema: ConfigEnvSchema,
    *,
    env_source: Mapping[str, str] | None,
    dotenv_layer: DotenvLayer | None,
    read_environ: bool,
    extra_policy_scope: Literal["all", "dotenv"],
) -> list[str]:
    """Candidate keys in scope that no field in the tree recognises, sorted.

    Gathers this load's candidate keys, then hands them to the shared
    `filter_unknown_env_vars()` engine, so `extra_policy` applies exactly the
    scope, recognition, and exemption rules every other namespace inspection
    uses. A dict load's candidates are exactly its keys, before prefix-scope
    filtering; each leaf's Python name is also recognised there, matching
    `load_from_dict()`'s documented field-name fallback. An environment load
    inspects the merged dotfile values and, unless *extra_policy_scope* is
    `"dotenv"`, the process environment (only when *read_environ*) — even
    though `override` picks only one of them as the value source: a key that
    would be ignored today is still a typo worth reporting. That process
    environment is read through `real_environ_keys()`, so on Windows an
    OS-uppercased key is matched to the declared spelling `load()` itself
    resolves, while the dotfile layer and a dict load stay strictly
    case-sensitive.

    The scope only narrows which sources are *checked*; it never changes which
    sources supply field values, so a `"dotenv"` load still reads the process
    environment for a field with no dotfile value and for `${VAR}` references.

    A tree with no boundary of its own has no scope to filter by, so every
    candidate is in scope: either it declares no `env_prefix` anywhere, or its
    empty-prefix root keeps a leaf that reads an unprefixed variable next to
    prefixed child sections. Both cases are reachable for the application's
    own dotfiles with `read_environ=False`, for a `"dotenv"`-scoped load, and
    for validating dict loads (whose candidates the caller's dict bounds);
    loads that read the ambient process environment are gated by
    `_check_strict_policy_scope`.
    """
    if env_source is not None:
        candidates = set(env_source) - schema.dict_field_names
    else:
        include_environ = read_environ and extra_policy_scope == "all"
        candidates = real_environ_keys(schema) if include_environ else set()
        if dotenv_layer is not None:
            candidates.update(dotenv_layer.values)
    return filter_unknown_env_vars(candidates, schema)


def _close_matches(schema: ConfigEnvSchema, names: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """Declared names closest to each of *names*, computed once per load.

    Only the tree's declared env-var names are candidates: an
    `extra_ignored_vars` entry is exempt from the scan, so it is never
    suggested as a spelling to steer a typo towards. Callers reach this only
    after a load has found an unknown key, so a clean load never builds the
    index.
    """
    index = _build_suggestion_index(schema.owned_prefixes, schema.env_names)
    return {name: _suggestions_for(name, index) for name in names}


def _check_unknown_env_vars(
    cls: type[DotEnvConfig],
    *,
    env_source: Mapping[str, str] | None,
    dotenv_layer: DotenvLayer | None,
    read_environ: bool,
    errors: list[ValidationError],
    schema: ConfigEnvSchema | None = None,
) -> None:
    """Apply the root class's `extra_policy` to one load.

    Called once per root load: the policy of the class named in `load()`,
    `reload()`, or `load_from_dict()` governs its whole nested tree, so
    nested loads never run it again — no duplicate warnings or errors.
    `warn` logs one names-only warning listing every unknown key, sorted, with
    the declared names closest to each key in parentheses; `forbid` appends one
    `UnknownFieldError` per key to *errors*, carrying the same close matches, so
    they aggregate with field errors like any other validation failure. Names
    and prefixes allowlisted through any class's `extra_ignored_vars` /
    `extra_ignored_prefixes` are recognised and never reported.

    Args:
        cls: The root config class whose policy and `extra_policy_scope` govern
            this load. The scope selects which layers are checked and never
            changes value loading.
        env_source: The mapping of a `load_from_dict()` call, else None.
        dotenv_layer: The merged dotfile layer, or None when the load has no
            file layer (a dict load).
        read_environ: Whether `os.environ` joins the candidate set — an
            environment load only; a dict load's candidates are its own keys.
        errors: The root load's collected errors; `forbid` appends to it.
        schema: The tree's already-computed `ConfigEnvSchema`, when the caller
            has one: `load()` / `reload()` compute it once for a strict policy
            and hand it on. `None` computes it here, as a dict load does (an
            ignored policy returns before either).
    """
    policy = cls.extra_policy
    if policy == "ignore":
        return
    if schema is None:
        try:
            schema = env_schema(cls)
        except TypeAliasResolutionError:
            # Field processing resolves the same annotation and reports a
            # field-scoped TypeCoercionError with its input masked. A partial
            # schema cannot support unknown-key classification, so defer to it.
            return
    unknown = _unknown_env_var_names(
        schema,
        env_source=env_source,
        dotenv_layer=dotenv_layer,
        read_environ=read_environ,
        extra_policy_scope=cls.extra_policy_scope,
    )
    if not unknown:
        return
    matches = _close_matches(schema, unknown)
    if policy == "warn":
        labelled = ", ".join(
            f"{name} (did you mean: {', '.join(matches[name])}?)" if matches[name] else name
            for name in unknown
        )
        logger.warning(
            f"{cls.__name__} extra_policy='warn': unknown environment variable(s) in "
            f"scope: {labelled}. Remove them, add matching fields, list them "
            "in extra_ignored_vars or extra_ignored_prefixes, or set "
            "extra_policy='forbid' to raise instead."
        )
        return
    errors.extend(
        UnknownFieldError(env_var_name=name, suggestions=matches[name]) for name in unknown
    )


def _check_strict_policy_scope(
    cls: type[DotEnvConfig], *, read_environ: bool
) -> ConfigEnvSchema | None:
    """Build a strict load's schema and reject an unscoped ambient scan.

    Only guards process-environment scans (`load()` / `reload()` with
    `read_environ=True` and `extra_policy_scope="all"`): `os.environ` is a
    shared, unbounded namespace, so without a prefix scope every unrelated
    variable would be reported as unknown. A dotfile-only load is config-owned
    and needs no prefix, a dict load's candidates are bounded by the caller's
    dict, and an `extra_policy_scope="dotenv"` load checks only the dotfiles
    while still reading the process environment for values.

    Args:
        cls: The root config class being loaded.
        read_environ: Whether this load reads the process environment.

    Returns:
        The tree's `ConfigEnvSchema` for every strict policy, so the caller can
        reuse it for unknown-key scanning without a second tree walk. `None`
        for an ignored policy.

    Raises:
        ValueError: If *cls* sets `extra_policy` to `warn`/`forbid`, the load
            reads the process environment, `extra_policy_scope` is `"all"`,
            and the tree has no prefix scope covering every leaf (see
            `validate_strict_policy_scope`).
    """
    if cls.extra_policy == "ignore":
        return None
    # Cyclic configs raise their existing ValueError from this walk, before
    # any dotfile I/O — the same fail-fast point as the scope check itself.
    try:
        schema = env_schema(cls)
    except TypeAliasResolutionError:
        # _load_fields() reports the bad annotation through _process_field(),
        # preserving the public TypeCoercionError and redacted field value.
        return None
    if read_environ and cls.extra_policy_scope == "all":
        validate_strict_policy_scope(
            cls,
            schema,
            subject=f"sets extra_policy={cls.extra_policy!r}",
            suggest_dotenv_scope=True,
        )
    return schema
