"""Namespace diagnostics across several config classes at once.

An application that composes sibling `DotEnvConfig` classes over one set of
`.env` files or one process environment can see sibling variables reported as
unknown when it runs a single config's `extra_policy="forbid"` inside an
overlapping prefix scope. `find_unknown_env_vars()` scans the same two sources
for a whole set of config classes, reports the variables none of them reads,
and attributes each one to the source it came from.

The classification is not reimplemented here. `dotenvmodel._schema` owns the
unknown-key engine and the per-root prefix-scope predicate, and
`merge_env_schemas()` unions the sibling trees, so a scan and an `extra_policy`
load can never disagree about what a key is or which prefixes bound it.

Names only from the scanned sources: no scanned value is returned or logged.
Dotfiles are parsed with interpolation off for the same reason — a
`${SECRET}` reference in a scanned file must not pull a value into memory.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotenvmodel._constants import DOTENV_READ_DOTFILES, ENV
from dotenvmodel._schema import (
    env_schema,
    filter_unknown_env_vars,
    merge_env_schemas,
    real_environ_keys,
    validate_strict_policy_scope,
)
from dotenvmodel.config import DotEnvConfig
from dotenvmodel.loading import (
    DotenvLayer,
    _validate_dotenv_layer,
    _validate_dotenv_layer_conflict,
    read_env_files,
    resolve_bool,
    resolve_load_params,
)

# Where an unknown variable was found: a `.env` layer or the environment.
type EnvVarSource = Literal["dotenv", "environ"]

# Canonical reporting order for `UnknownEnvVar.sources`: alphabetical, so the
# dotfile layer is named before the process environment.
_SOURCES: tuple[EnvVarSource, ...] = ("dotenv", "environ")


@dataclass(frozen=True, slots=True, kw_only=True)
class UnknownEnvVar:
    """One variable no scanned config class reads.

    Attributes:
        name: The variable's name, exactly as spelled in its source (POSIX
            `surrogateescape` bytes survive verbatim).
        sources: Every source the name was found in, in canonical order:
            `("dotenv",)`, `("environ",)`, or `("dotenv", "environ")`.
        suggestions: Close matches among the scanned configs' declared env-var
            names and root selectors, nearest first (at most three, similarity
            at least 0.6). Empty when suggestions were not requested.
    """

    name: str
    sources: tuple[EnvVarSource, ...]
    suggestions: tuple[str, ...] = ()


def find_unknown_env_vars(
    configs: Iterable[type[DotEnvConfig]],
    *,
    env: str | None = None,
    env_dir: Path | str | None = None,
    override: bool | None = None,
    read_dotfiles: bool | None = None,
    read_environ: bool | None = None,
    load_local: bool | None = None,
    environ: Mapping[str, str] | None = None,
    dotenv_layer: DotenvLayer | None = None,
    extra_ignored_vars: Iterable[str] = (),
    extra_ignored_prefixes: Iterable[str] = (),
    include_suggestions: bool = True,
) -> list[UnknownEnvVar]:
    """Report variables none of *configs* reads, sorted by name.

    When to use:
        - As a pre-flight check for a multi-config application whose configs
          share `.env` files or the process environment, so a typo or a stale
          variable is reported once for the whole set instead of tripping one
          config's `extra_policy="forbid"` on a sibling's legitimate keys
        - To inspect a deployment's variables without loading any config

    A variable is unknown when it is inside the combined candidate scope and none
    of the scanned trees reads it or exempts it. Recognition is exactly
    `extra_policy`'s: every leaf field's env-var name (aliases included), the
    root classes' `env_selector_var` names, every class's `extra_ignored_vars`
    and `extra_ignored_prefixes`, plus the *extra* exemptions passed here. A
    prefix exemption only counts when it is at least as specific as the longest
    declared `env_prefix` the variable matches, exactly as in a single load, so
    a broad entry in one sibling cannot hide a more-specific section in
    another. The combined scope is the union of every tree's prefixes — unless
    any tree is unscoped, in which case the scan is unscoped and sees every
    candidate while still comparing exemptions against every declared prefix.

    The process environment and the merged `.env` files are both inspected,
    as *read_environ* and *read_dotfiles* select: a key that would be ignored
    today is still a typo worth reporting. Candidate scope compares
    case-insensitively, while exact and prefix exemptions stay literal. On
    Windows the real process environment is matched to declared spellings the
    way `load()` reads it; a `.env` key or an explicit *environ* mapping stays
    case-sensitive on every platform. A class's `extra_policy_scope` narrows a
    `load()` scan only; pass `read_environ=False` here to leave the ambient
    environment out of this one.

    Args:
        configs: The config classes whose combined surface defines what is
            known. Duplicates are collapsed; an empty iterable scans nothing
            and returns immediately without touching the filesystem.
        env: Environment name for the `.env.{env}` files, or None to use the
            config classes' `env_selector_var` and then `ENV`. When the scan
            reads the dotfile cascade and the classes resolve to more than one
            distinct selector (including mixing a declared `env_selector_var`
            with a selector-less root that uses `ENV`) while *env* is None,
            the scan cannot know which environment to read and raises.
        env_dir: Base directory for the `.env` cascade, or None for
            `DOTENV_DIR` and then the current working directory.
        override: Passed through to the load-parameter resolution for parity
            with `load()`; it does not change which keys are reported.
        read_dotfiles: Whether to read the `.env` cascade at all, or None for
            `DOTENV_READ_DOTFILES`. Providing *dotenv_layer* with this None
            reads that layer, matching `load()`.
        read_environ: Whether the process environment joins the scan, or None
            for `DOTENV_READ_ENVIRON` (providing *environ* with this None scans
            that mapping, matching `load()`).
        load_local: Whether to include `.local` files, or None for the
            environment-aware default.
        environ: An explicit environment mapping to scan instead of
            `os.environ`. Keys must be `str` (`os.environb` is rejected). A
            mapping is caller-bounded, so a tree without a prefix scope is
            acceptable here.
        dotenv_layer: An already-read dotfile layer to scan instead of reading
            the cascade. Its `values` keys are the candidates; its values are
            never touched.
        extra_ignored_vars: Additional exact names to recognise, on top of the
            trees' own `extra_ignored_vars`.
        extra_ignored_prefixes: Additional literal prefixes to recognise, on
            top of the trees' own `extra_ignored_prefixes`. They follow the
            same longest-prefix-wins rule against every declared prefix.
        include_suggestions: Whether to attach typo suggestions (default True).

    Returns:
        The unknown variables, sorted by name. Empty when every candidate is
        understood or out of scope.

    Raises:
        TypeError: If *include_suggestions* is not a `bool`, an ignore iterable
            is a bare `str`/`bytes`/`bytearray` or holds a non-`str` item,
            *environ* is not a `str`-keyed mapping, or *configs* is not an
            iterable of concrete `DotEnvConfig` subclasses.
        ValueError: If an ignore entry is blank, *read_dotfiles* is False while
            *dotenv_layer* is given, *read_environ* is False while *environ* is
            given, the config classes declare conflicting selectors with *env*
            None when the scan reads the dotfile cascade, the environment name
            is invalid, or a tree has no usable prefix scope while the scan
            would read the unbounded ambient environment. All of these are
            raised before any dotfile is read.
        TypeAliasResolutionError: If a scanned field's annotation contains a
            type alias that cannot be expanded.
        FileNotFoundError: If the resolved `.env` directory does not exist.
        NotADirectoryError: If the resolved `.env` directory is not a directory.

    Example:
        ```python
        from dotenvmodel import find_unknown_env_vars

        for unknown in find_unknown_env_vars([AppConfig, WorkerConfig]):
            print(unknown.name, unknown.sources, unknown.suggestions)
        ```

    See Also:
        - [`DotEnvConfig.extra_policy`][dotenvmodel.config.DotEnvConfig.extra_policy]:
            The same rules applied to one tree at load time.
        - [`read_env_files`][dotenvmodel.loading.read_env_files]: The cascade read this uses.
    """
    include_suggestions = _require_bool(include_suggestions, "include_suggestions")
    caller_ignored_vars = _validate_ignore_entries(extra_ignored_vars, "extra_ignored_vars")
    caller_ignored_prefixes = _validate_ignore_entries(
        extra_ignored_prefixes, "extra_ignored_prefixes"
    )
    _validate_environ(environ)
    _validate_dotenv_layer(dotenv_layer)
    _validate_dotenv_layer_conflict(read_dotfiles, dotenv_layer)
    if read_environ is False and environ is not None:
        raise ValueError(
            "read_environ=False contradicts environ: nothing would be read from the "
            "mapping. Omit one of them."
        )

    roots = _materialize_configs(configs)
    if not roots:
        return []

    # One walk per distinct root; a cyclic tree raises here, before any I/O.
    schemas = [env_schema(config_cls) for config_cls in roots]
    merged = merge_env_schemas(schemas)

    # Resolve read_dotfiles once so class selectors are only consulted and
    # validated when the scan will actually read the dotfile cascade (never
    # for a pre-read dotenv_layer or read_dotfiles=False), without
    # double-reading DOTENV_READ_DOTFILES.
    resolved_read_dotfiles = (
        True
        if dotenv_layer is not None and read_dotfiles is None
        else resolve_bool(read_dotfiles, DOTENV_READ_DOTFILES, default=True)
    )
    will_read_cascade = dotenv_layer is None and bool(resolved_read_dotfiles)
    selector = _resolve_selector(roots, env=env, read_cascade=will_read_cascade)
    params = resolve_load_params(
        env,
        env_selector_var=selector,
        override=override,
        env_dir=env_dir,
        read_dotfiles=resolved_read_dotfiles,
        # An explicit mapping is a source in its own right, so it wins over a
        # DOTENV_READ_ENVIRON env var that would switch that source off — the
        # same tier rule load() applies to explicit arguments.
        read_environ=True if environ is not None and read_environ is None else read_environ,
        load_local=load_local,
    )

    if params.read_environ and environ is None:
        # The ambient process environment is shared and unbounded: each root
        # must bring its own scope before any dotfile is read, exactly as a
        # strict extra_policy load requires.
        for config_cls, schema in zip(roots, schemas, strict=True):
            validate_strict_policy_scope(
                config_cls,
                schema,
                subject="scans the process environment for unknown variables",
            )

    layer = dotenv_layer
    if layer is None and params.read_dotfiles:
        # interpolate=False: a ${SECRET} reference in a scanned file must not
        # pull a secret value into memory for a scan that reports names only.
        # Pass the resolved LoadParams record directly so an explicit
        # read_dotfiles=True is preserved instead of falling back to an ambient
        # DOTENV_READ_DOTFILES=false env var inside read_env_files().
        layer = read_env_files(params=params, interpolate=False)

    # Only the implicit process environment gets the declared-spelling parity
    # `load()` has on Windows; a caller-supplied mapping stays case-sensitive
    # exactly as given on every platform.
    if params.read_environ:
        environ_keys = set(environ) if environ is not None else real_environ_keys(merged)
    else:
        environ_keys = set()
    keys_by_source: dict[EnvVarSource, set[str]] = {
        "dotenv": set(layer.values) if layer is not None else set(),
        "environ": environ_keys,
    }
    unknowns = filter_unknown_env_vars(
        keys_by_source["dotenv"] | keys_by_source["environ"],
        merged,
        extra_ignored_vars=caller_ignored_vars,
        extra_ignored_prefixes=caller_ignored_prefixes,
    )
    known_names = sorted(merged.env_names) if include_suggestions and unknowns else []

    return [
        UnknownEnvVar(
            name=name,
            sources=tuple(source for source in _SOURCES if name in keys_by_source[source]),
            suggestions=tuple(difflib.get_close_matches(name, known_names, n=3, cutoff=0.6)),
        )
        for name in unknowns
    ]


def _require_bool(value: object, name: str) -> bool:
    """Return *value* if it is strictly a `bool`; reject `1`/`"yes"` and friends.

    A truthy non-bool here usually means a caller passed a flag through a
    string tier by mistake, and silently accepting it would make the scan's
    output depend on Python truthiness rather than the documented switch.
    """
    if not isinstance(value, bool):
        # Type name only: a mistyped flag may be a mapping that holds real
        # environment values, so no `repr` of it may reach the message.
        raise TypeError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _validate_ignore_entries(raw: Iterable[str], name: str) -> tuple[str, ...]:
    """Materialize and validate one caller-supplied exemption iterable.

    The exemptions are matched literally against variable names, so they are
    validated as names: a bare `str` is almost always a missing tuple comma,
    and a blank entry could never match anything. Entries are kept verbatim,
    like the class-level allowlists, and the iterable is consumed once.
    """
    if isinstance(raw, (str, bytes, bytearray)):
        raise TypeError(
            f"{name} must be an iterable of str, got a single {type(raw).__name__}; "
            "wrap it in a tuple"
        )
    try:
        entries = tuple(raw)
    except TypeError as exc:
        raise TypeError(f"{name} must be an iterable of str, got {type(raw).__name__}") from exc
    for item in entries:
        if not isinstance(item, str):
            # Type name only: an accidentally passed mapping or environ.items()
            # entry may contain real environment values.
            raise TypeError(f"{name} entries must be str, got {type(item).__name__}")
        if not item.strip():
            raise ValueError(f"{name} entries must be non-empty strings, got {item!r}")
    return entries


def _validate_environ(environ: object) -> None:
    """Reject an *environ* that is not a str-keyed mapping, without echoing values.

    Keys are checked because `os.environb` is a real, plausible argument that
    would otherwise fail deep inside the scope filter with a bytes/str error
    that never mentions *environ*.
    """
    if environ is None:
        return
    if not isinstance(environ, Mapping):
        # No repr: the caller may have handed over a mapping of real values,
        # and this module must never put an environment value in a message.
        raise TypeError(
            f"environ must be a Mapping[str, str] or None, got {type(environ).__name__}"
        )
    for name in environ:
        if not isinstance(name, str):
            raise TypeError(
                "environ keys must be str (use os.environ rather than os.environb), "
                f"got {type(name).__name__}"
            )


def _materialize_configs(configs: Iterable[type[DotEnvConfig]]) -> tuple[type[DotEnvConfig], ...]:
    """Validate *configs* entries and return them deduplicated, in order.

    The base class itself is rejected: it declares no fields, so scanning it
    would silently contribute nothing while looking like a configured root.
    """
    try:
        entries = tuple(configs)
    except TypeError as exc:
        raise TypeError(
            f"configs must be an iterable of DotEnvConfig subclasses, got {type(configs).__name__}"
        ) from exc
    for entry in entries:
        if not isinstance(entry, type) or not issubclass(entry, DotEnvConfig):
            # Type name only: a mistyped entry may be a mapping that holds values.
            raise TypeError(
                f"configs entries must be DotEnvConfig subclasses, got {type(entry).__name__}"
            )
        if entry is DotEnvConfig:
            raise TypeError(
                "configs entries must be concrete DotEnvConfig subclasses, not "
                "DotEnvConfig itself, which declares no fields"
            )
    return tuple(dict.fromkeys(entries))


def _resolve_selector(
    roots: tuple[type[DotEnvConfig], ...],
    *,
    env: str | None,
    read_cascade: bool = True,
) -> str | None:
    """Return the single selector the scanned classes agree on.

    An explicit *env* argument settles the environment outright, and a scan
    that does not read the dotfile cascade (*read_cascade* False) never selects
    a cascade environment; in either case selectors are irrelevant and ``None``
    is returned without consulting them. A selector-less root
    (``env_selector_var is None``) selects via the default ``ENV`` variable —
    the same effective selector as ``env_selector_var="ENV"`` — so mixing a
    selector-less root with a root declaring a different selector is a conflict
    whenever the scan reads the dotfile cascade.
    """
    if env is not None or not read_cascade:
        return None
    effective_selectors = {config_cls.env_selector_var or ENV for config_cls in roots}
    if len(effective_selectors) > 1:
        has_default = any(config_cls.env_selector_var is None for config_cls in roots)
        labels = [
            "ENV (default)" if name == ENV and has_default else name
            for name in sorted(effective_selectors)
        ]
        names = ", ".join(labels)
        raise ValueError(
            f"configs declare conflicting env_selector_var settings ({names}), so the "
            "environment to scan is ambiguous. Pass env= to name it explicitly."
        )
    selector = next(iter(effective_selectors))
    return None if selector == ENV else selector
