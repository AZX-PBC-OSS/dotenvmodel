"""Namespace diagnostics across several config classes at once.

An application that composes sibling `DotEnvConfig` classes over one set of
`.env` files or one process environment can see sibling variables reported as
unknown when it runs a single config's `extra_policy="forbid"` inside an
overlapping prefix scope. `inspect_env_vars()` scans the same two sources for a
whole set of config classes and partitions the in-scope candidates into the
recognized, ignored, and unknown buckets. `find_unknown_env_vars()` is its
unknown-only projection.

The classification is not reimplemented here. `dotenvmodel._schema` owns the
disposition engine and the per-root prefix-scope predicate, and
`merge_env_schemas()` unions the sibling trees, so a scan and an `extra_policy`
load can never disagree about what a key is or which prefixes bound it.

Names only from the scanned sources: no scanned value is returned or logged.
Dotfiles are parsed with interpolation off for the same reason — a
`${SECRET}` reference in a scanned file must not pull a value into memory.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal

from dotenvmodel._constants import DOTENV_READ_DOTFILES, ENV
from dotenvmodel._schema import (
    env_schema,
    iter_env_var_dispositions,
    merge_env_schemas,
    real_environ_keys,
    validate_strict_policy_scope,
)
from dotenvmodel._suggestions import _build_suggestion_index, _suggestions_for
from dotenvmodel.config import DotEnvConfig
from dotenvmodel.loading import (
    DotenvLayer,
    LoadParams,
    _validate_dotenv_layer,
    _validate_dotenv_layer_conflict,
    _validate_environ,
    _validate_environ_conflict,
    _validate_load_params,
    read_env_files,
    resolve_bool,
    resolve_env_dir,
    resolve_env_name,
    resolve_load_params,
)

# Where a classified variable was found: a `.env` layer or the environment.
type EnvVarSource = Literal["dotenv", "environ"]

# Canonical reporting order for per-variable source attribution: alphabetical,
# so the dotfile layer is named before the process environment.
_SOURCES: tuple[EnvVarSource, ...] = ("dotenv", "environ")

# Shared default for `EnvScanReport.sources`, so a default-constructed report
# holds one immutable empty mapping instead of allocating a fresh one per scan.
_EMPTY_SOURCES: Final[Mapping[str, tuple[EnvVarSource, ...]]] = MappingProxyType({})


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
            at least 0.6). A variable's own declared `env_prefix` is stripped
            before comparing, so a prefix shared by many declared names cannot
            make unrelated suffixes look alike; a variable that matches no
            declared prefix is compared by its full name and can therefore
            suggest a misspelled prefix. A prefixed variable also draws from
            unprefixed names — names that match none of the scanned trees'
            declared `env_prefix` values (such as bare fields, root selectors,
            and absolute aliases outside any scanned prefix). Longest-prefix
            stripping never retries a shorter ancestor prefix and intentionally
            trades some cross-prefix recall (for example, a key under `APP_`
            against a field under `APP_TELEMETRY_`) for higher precision. With
            `include_ignored_in_suggestions=True`, the pool also holds the
            exact-ignored names, after the declared ones. Empty when
            suggestions were not requested.
    """

    name: str
    sources: tuple[EnvVarSource, ...]
    suggestions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class EnvScanReport:
    """Value-free partition of every in-scope candidate variable a scan inspected.

    Returned by `inspect_env_vars()`. Out-of-scope variables (keys belonging to
    unrelated namespaces outside the scanned trees' declared prefixes and
    unscoped names) are omitted, so `recognized`, `ignored`, and `unknown` are
    sorted, unique, pairwise disjoint, and partition every in-scope candidate
    variable. `recognized` and `ignored` are tuples of variable names;
    `unknown` is a tuple of `UnknownEnvVar` records containing names, sources,
    and suggested names, never values.

    Attributes:
        recognized: Sorted tuple of variable names present in a scanned source
            that some scanned config class reads: every leaf field's env-var
            name (aliases included) and the root classes' `env_selector_var`
            names. On Windows (`os.name == "nt"`), an ambient `os.environ` key
            is recorded under the declared spelling(s) it backs rather than its
            OS-uppercased source spelling.
        ignored: Sorted tuple of in-scope variable names no field reads but an
            exact or prefix exemption allowlists: the scanned classes'
            `extra_ignored_vars` / `extra_ignored_prefixes` plus the caller's
            `extra_ignored_vars` / `extra_ignored_prefixes`. Exact names appear
            in their literal spelling; prefix exemptions keep the candidate's
            own name.
        unknown: Sorted tuple of `UnknownEnvVar` records for the in-scope
            variables none of the scanned classes reads or exempts, each with
            the source(s) it was found in and its typo suggestions (never
            values). Identical to `find_unknown_env_vars()`'s result.
            `report.sources[unknown.name]` is always `unknown.sources`.
        sources: Read-only mapping from every in-scope variable name to the
            scanned source(s) it was found in, in canonical order: `("dotenv",)`
            (a `.env` layer), `("environ",)` (the process environment or an
            explicit *environ* mapping), or `("dotenv", "environ")`. Its keys
            are exactly the names in `recognized`, `ignored`, and `unknown`
            (sorted, the same spellings, Windows declared-key parity
            included), and it never holds an out-of-scope name. A dict passed
            to the constructor is snapshotted, so later mutations of the
            caller's dict are not visible.

    The report retains variable names and, per name, which scanned source(s)
    it was found in, never a variable value: no dotfile layer, load
    parameters, schemas, or config classes are kept, so its `repr` contains
    no variable values.
    """

    recognized: tuple[str, ...] = ()
    ignored: tuple[str, ...] = ()
    unknown: tuple[UnknownEnvVar, ...] = ()
    # `hash=False` keeps `hash()` over the three name tuples only: a mapping is
    # unhashable, but it still joins equality and `repr` (`compare=True`,
    # `repr=True`).
    sources: Mapping[str, tuple[EnvVarSource, ...]] = field(default=_EMPTY_SOURCES, hash=False)

    def __post_init__(self) -> None:
        if self.sources is _EMPTY_SOURCES:
            return
        if not isinstance(self.sources, Mapping):
            # Type name only: a mistyped mapping may hold real variable values.
            raise TypeError(f"sources must be a Mapping, got {type(self.sources).__name__}")
        # Snapshot into a read-only mapping detached from the caller's dict.
        object.__setattr__(self, "sources", MappingProxyType(dict(self.sources)))


def inspect_env_vars(
    configs: Iterable[type[DotEnvConfig]],
    *,
    env: str | None = None,
    env_dir: Path | str | None = None,
    override: bool | None = None,
    read_dotfiles: bool | None = None,
    read_environ: bool | None = None,
    load_local: bool | None = None,
    params: LoadParams | None = None,
    environ: Mapping[str, str] | None = None,
    dotenv_layer: DotenvLayer | None = None,
    extra_ignored_vars: Iterable[str] = (),
    extra_ignored_prefixes: Iterable[str] = (),
    include_suggestions: bool = True,
    include_ignored_in_suggestions: bool = False,
) -> EnvScanReport:
    """Partition every in-scope candidate variable into recognized, ignored, and unknown buckets.

    When to use:
        - As a pre-flight check for a multi-config application whose configs
          share `.env` files or the process environment, so a typo or a stale
          variable is reported once for the whole set instead of tripping one
          config's `extra_policy="forbid"` on a sibling's legitimate keys
        - To audit which ambient variables a deployment actually supplies and
          which ones are exempted, not only the ones nothing reads

    Out-of-scope variables (keys belonging to unrelated namespaces outside the
    scanned trees' declared prefixes and unscoped names) are omitted, so the
    report partitions every in-scope candidate variable. A variable is unknown
    when it is inside the combined candidate scope and none of the scanned
    trees reads it or exempts it. Recognition is exactly `extra_policy`'s:
    every leaf field's env-var name (aliases included), the root classes'
    `env_selector_var` names, every class's `extra_ignored_vars` and
    `extra_ignored_prefixes`, plus the *extra* exemptions passed here. A
    prefix exemption only counts when it is at least as specific as the longest
    declared `env_prefix` the variable matches, exactly as in a single load, so
    a broad entry in one sibling cannot hide a more-specific section in
    another. The combined scope is the union of every tree's prefixes — unless
    any tree is unscoped, in which case the scan is unscoped and sees every
    candidate while still comparing exemptions against every declared prefix.

    The process environment and the merged `.env` files are both inspected,
    as *read_environ* and *read_dotfiles* select: a key that would be ignored
    today is still a typo worth reporting. Pass *params* to reuse a record an
    earlier call settled instead of resolving the knobs from the ambient
    environment again. Candidate scope compares
    case-insensitively, while exact and prefix exemptions stay literal. On
    Windows (`os.name == "nt"`), the real process environment is matched to
    declared spellings the way `load()` reads it, so `recognized` records the
    declared spelling backed by an ambient `os.environ` key rather than its
    OS-uppercased source spelling; a `.env` key or an explicit *environ*
    mapping stays case-sensitive on every platform. A class's
    `extra_policy_scope` narrows a `load()` scan only; pass
    `read_environ=False` here to leave the ambient environment out of this one.

    Args:
        configs: The config classes whose combined surface defines what is
            known. Duplicates are collapsed; an empty iterable scans nothing
            and returns an empty report without touching the filesystem.
        env: Environment name for the `.env.{env}` files, or None to use the
            config classes' `env_selector_var` and then `ENV`. When no *params*
            record is supplied, the scan reads the dotfile cascade, and the
            classes resolve to more than one distinct selector (including
            mixing a declared `env_selector_var` with a selector-less root that
            uses `ENV`) while *env* is None, the scan cannot know which
            environment to read and raises.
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
        params: An already-resolved `LoadParams` record, typically
            `config.loaded_with()` or
            `resolve_load_params(..., env_selector_var=Config.env_selector_var)`,
            whose knobs fill every argument left as None here. When `env=` is
            omitted, a bare `resolve_load_params()` ignores class-level
            `env_selector_var` selectors and reads `ENV`, so prefer
            `config.loaded_with()` or pass `env_selector_var=` explicitly when
            a class declares a custom selector. An explicit non-`None`
            keyword still wins over the record. Supplying a record settles
            the environment outright, so the scan never consults ambient
            `ENV`, a class's `env_selector_var`, or any `DOTENV_*` variable;
            classes with differing selectors therefore do not conflict. A
            supplied *dotenv_layer* or *environ* still promotes the
            corresponding `read_dotfiles` / `read_environ` setting to True,
            exactly as it does without a record.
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
        include_suggestions: Whether to attach typo suggestions to unknown
            variables (default True). Suggestions compare a variable against
            the declared names with its own declared `env_prefix` stripped, so
            a shared prefix stem does not inflate the similarity of unrelated
            suffixes.
        include_ignored_in_suggestions: Whether exact-ignored names join the
            pool unknown variables are compared against (default False). It
            adds every exact `extra_ignored_vars` name declared by the scanned
            classes or passed here, whether or not it is currently set, and
            never a prefix exemption. Declared names still rank ahead of
            ignored ones that share their comparison key (two names whose
            folded suffix is the same, such as `APP_PORT` and `APP_Port`);
            between two different keys, the similarity score decides, and
            `difflib` orders an exact score tie. Requires *include_suggestions*;
            combining it with `include_suggestions=False` raises.

    Returns:
        A value-free `EnvScanReport` partitioning every in-scope candidate
        variable (out-of-scope variables are omitted). `recognized` and
        `ignored` are sorted, unique tuples of variable names; `unknown` is a
        sorted, unique tuple of `UnknownEnvVar` records containing names,
        sources, and suggested names, never values. `sources` maps every
        name in the three buckets to the scanned source(s) it was found in,
        with the same sorted, value-free keys. The buckets are pairwise
        disjoint and retain no source values.

    Raises:
        TypeError: If *include_suggestions* or *include_ignored_in_suggestions*
            is not a `bool`, an ignore iterable is a bare
            `str`/`bytes`/`bytearray` or holds a non-`str` item, *params* is
            not a `LoadParams` record, *environ* is not a `str`-keyed mapping,
            or *configs* is not an iterable of concrete `DotEnvConfig`
            subclasses.
        ValueError: If *include_ignored_in_suggestions* is True while
            *include_suggestions* is False, an ignore entry is blank,
            *read_dotfiles* is False while *dotenv_layer* is given,
            *read_environ* is False while *environ* is given, the config
            classes declare conflicting selectors with *env* and *params* both
            None when the scan reads the dotfile cascade, a hand-built
            *params* record still has unresolved (`None`) fields after
            explicit keyword overrides and *dotenv_layer* / *environ*
            promotions, the environment name is invalid, or a tree has no
            usable prefix scope while the scan would read the unbounded
            ambient environment. All of these are raised before any dotfile is
            read.
        TypeAliasResolutionError: If a scanned field's annotation contains a
            type alias that cannot be expanded.
        FileNotFoundError: If the resolved `.env` directory does not exist.
        NotADirectoryError: If the resolved `.env` directory is not a directory.
        OSError: If reading a dotfile via
            `read_env_files(..., interpolate=False)` fails with an I/O error.
        UnicodeDecodeError: If a dotfile is not valid UTF-8. Propagates
            directly from `read_env_files(..., interpolate=False)`; its
            `object` attribute holds the raw file bytes, so callers that
            serialize exception objects for untrusted or non-UTF-8 files should
            avoid logging `repr(exc)` or pass a pre-parsed `dotenv_layer` or
            `read_dotfiles=False`.

    Example:
        ```python
        from dotenvmodel import inspect_env_vars

        report = inspect_env_vars([AppConfig, WorkerConfig])
        print(report.recognized, report.ignored, report.unknown)
        ```

    See Also:
        - [`find_unknown_env_vars`][dotenvmodel.diagnostics.find_unknown_env_vars]:
            The unknown-only projection of this report.
        - [`DotEnvConfig.extra_policy`][dotenvmodel.config.DotEnvConfig.extra_policy]:
            The same rules applied to one tree at load time.
        - [`read_env_files`][dotenvmodel.loading.read_env_files]: The cascade read this uses.
    """
    include_suggestions = _require_bool(include_suggestions, "include_suggestions")
    include_ignored_in_suggestions = _require_bool(
        include_ignored_in_suggestions, "include_ignored_in_suggestions"
    )
    if include_ignored_in_suggestions and not include_suggestions:
        raise ValueError(
            "include_ignored_in_suggestions=True contradicts include_suggestions=False: "
            "ignored names only ever widen the pool suggestions are drawn from. "
            "Enable suggestions or drop include_ignored_in_suggestions."
        )
    caller_ignored_vars = _validate_ignore_entries(extra_ignored_vars, "extra_ignored_vars")
    caller_ignored_prefixes = _validate_ignore_entries(
        extra_ignored_prefixes, "extra_ignored_prefixes"
    )
    _validate_load_params(params)
    _validate_environ(environ)
    _validate_dotenv_layer(dotenv_layer)
    _validate_dotenv_layer_conflict(read_dotfiles, dotenv_layer)
    _validate_environ_conflict(read_environ, environ)

    roots = _materialize_configs(configs)
    if not roots:
        return EnvScanReport()

    # One walk per distinct root; a cyclic tree raises here, before any I/O.
    schemas = [env_schema(config_cls) for config_cls in roots]
    merged = merge_env_schemas(schemas)

    if params is not None:
        # A supplied record settles every knob itself, so the ambient `ENV` and
        # `DOTENV_*` variables and the roots' `env_selector_var` settings are
        # never consulted and cannot emit a malformed-knob warning. An explicit
        # non-None keyword still wins over the recorded value.
        effective_env = params.env if env is None else env
        if effective_env is None:
            # `resolve_env_name(None)` means "consult the ambient tiers", which
            # is never valid for a record that must already be resolved.
            raise ValueError(
                "Invalid environment name: a supplied LoadParams.env must be a resolved string"
            )
        effective_env_dir = params.env_dir if env_dir is None else env_dir
        effective_override = params.override if override is None else override
        effective_read_dotfiles = params.read_dotfiles if read_dotfiles is None else read_dotfiles
        effective_read_environ = params.read_environ if read_environ is None else read_environ
        effective_load_local = params.load_local if load_local is None else load_local
        if dotenv_layer is not None:
            # The snapshot is the whole file layer, so a recorded
            # `read_dotfiles=False` cannot switch it off: Tier 1 beats the
            # record, exactly as it beats the ambient tier. Only an explicit
            # `False`, rejected above, genuinely contradicts it.
            effective_read_dotfiles = True
        if environ is not None:
            # Likewise an explicit mapping is its own source (an empty one
            # included), so it beats a recorded `read_environ=False` and never
            # falls back to the process environment.
            effective_read_environ = True
        for field_name, value in (
            ("env_dir", effective_env_dir),
            ("override", effective_override),
            ("read_dotfiles", effective_read_dotfiles),
            ("read_environ", effective_read_environ),
            ("load_local", effective_load_local),
        ):
            if value is None:
                # A record must stay resolved after overlays and promotions:
                # unresolved fields either alter scanning silently or let
                # read_env_files() reopen an ambient DOTENV_* tier.
                raise ValueError(
                    f"Invalid LoadParams.{field_name}: a supplied record must contain "
                    "resolved values"
                )
        resolved = LoadParams(
            env=resolve_env_name(effective_env),
            override=effective_override,
            env_dir=resolve_env_dir(effective_env_dir),
            read_dotfiles=effective_read_dotfiles,
            read_environ=effective_read_environ,
            load_local=effective_load_local,
        )
    else:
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
        resolved = resolve_load_params(
            env,
            env_selector_var=selector,
            override=override,
            env_dir=env_dir,
            read_dotfiles=resolved_read_dotfiles,
            # An explicit mapping is a source in its own right, so it wins over
            # a DOTENV_READ_ENVIRON env var that would switch that source off —
            # the same tier rule load() applies to explicit arguments.
            read_environ=(True if environ is not None and read_environ is None else read_environ),
            load_local=load_local,
        )

    if resolved.read_environ and environ is None:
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
    if layer is None and resolved.read_dotfiles:
        # interpolate=False: a ${SECRET} reference in a scanned file must not
        # pull a secret value into memory for a scan that reports names only.
        # Pass the resolved LoadParams record directly so an explicit
        # read_dotfiles=True is preserved instead of falling back to an ambient
        # DOTENV_READ_DOTFILES=false env var inside read_env_files().
        layer = read_env_files(params=resolved, interpolate=False)

    # Only the implicit process environment gets the declared-spelling parity
    # `load()` has on Windows; a caller-supplied mapping stays case-sensitive
    # exactly as given on every platform.
    if resolved.read_environ:
        environ_keys = set(environ) if environ is not None else real_environ_keys(merged)
    else:
        environ_keys = set()
    keys_by_source: dict[EnvVarSource, set[str]] = {
        "dotenv": set(layer.values) if layer is not None else set(),
        "environ": environ_keys,
    }
    recognized: list[str] = []
    ignored: list[str] = []
    unknowns: list[str] = []
    attribution: dict[str, tuple[EnvVarSource, ...]] = {}
    for name, disposition in iter_env_var_dispositions(
        keys_by_source["dotenv"] | keys_by_source["environ"],
        merged,
        extra_ignored_vars=caller_ignored_vars,
        extra_ignored_prefixes=caller_ignored_prefixes,
    ):
        # One attribution per classified name, reused for the unknown record.
        # Annotated explicitly: inference widens the literal elements to plain
        # str, which the dict's tuple[EnvVarSource, ...] value type rejects.
        var_sources: tuple[EnvVarSource, ...] = tuple(
            source for source in _SOURCES if name in keys_by_source[source]
        )
        attribution[name] = var_sources
        if disposition == "recognized":
            recognized.append(name)
        elif disposition == "ignored":
            ignored.append(name)
        else:
            unknowns.append(name)

    # One index for the whole scan: building it is only worth it when the scan
    # reports something and the caller asked for suggestions. Exact-ignored
    # names are a declared surface, so they join the pool whether or not they
    # are currently set; prefix exemptions never do, because they name no
    # complete variable to suggest.
    ignored_targets = (
        merged.ignored_vars | frozenset(caller_ignored_vars)
        if include_ignored_in_suggestions
        else ()
    )
    index = (
        _build_suggestion_index(merged.owned_prefixes, merged.env_names, ignored_targets)
        if include_suggestions and unknowns
        else None
    )

    return EnvScanReport(
        recognized=tuple(recognized),
        ignored=tuple(ignored),
        unknown=tuple(
            UnknownEnvVar(
                name=name,
                sources=attribution[name],
                suggestions=() if index is None else _suggestions_for(name, index),
            )
            for name in unknowns
        ),
        # Sorted explicitly: the disposition iterator yields names in order,
        # but the report's sorted-keys contract should not lean on that detail.
        sources=dict(sorted(attribution.items())),
    )


def find_unknown_env_vars(
    configs: Iterable[type[DotEnvConfig]],
    *,
    env: str | None = None,
    env_dir: Path | str | None = None,
    override: bool | None = None,
    read_dotfiles: bool | None = None,
    read_environ: bool | None = None,
    load_local: bool | None = None,
    params: LoadParams | None = None,
    environ: Mapping[str, str] | None = None,
    dotenv_layer: DotenvLayer | None = None,
    extra_ignored_vars: Iterable[str] = (),
    extra_ignored_prefixes: Iterable[str] = (),
    include_suggestions: bool = True,
    include_ignored_in_suggestions: bool = False,
) -> list[UnknownEnvVar]:
    """Report variables none of *configs* reads, sorted by name.

    The unknown-only projection of `inspect_env_vars()`: it takes the identical
    arguments and returns `list(inspect_env_vars(...).unknown)` from one schema
    walk and one source read, so the two surfaces can never disagree. Prefer
    this when only the unknown names matter; call `inspect_env_vars()` to see
    the recognized and ignored names as well.

    Args:
        configs: The config classes whose combined surface defines what is
            known. Duplicates are collapsed; an empty iterable scans nothing
            and returns immediately without touching the filesystem.
        env: Environment name for the `.env.{env}` files, or None to use the
            config classes' `env_selector_var` and then `ENV` (a supplied
            *params* record settles the environment instead).
        env_dir: Base directory for the `.env` cascade, or None for
            `DOTENV_DIR` and then the current working directory.
        override: Passed through to the load-parameter resolution for parity
            with `load()`; it does not change which keys are reported.
        read_dotfiles: Whether to read the `.env` cascade at all, or None for
            `DOTENV_READ_DOTFILES`.
        read_environ: Whether the process environment joins the scan, or None
            for `DOTENV_READ_ENVIRON`.
        load_local: Whether to include `.local` files, or None for the
            environment-aware default.
        params: An already-resolved `LoadParams` record whose knobs fill every
            argument left as None here, exactly as on `inspect_env_vars()`.
        environ: An explicit environment mapping to scan instead of
            `os.environ`.
        dotenv_layer: An already-read dotfile layer to scan instead of reading
            the cascade.
        extra_ignored_vars: Additional exact names to recognise, on top of the
            trees' own `extra_ignored_vars`.
        extra_ignored_prefixes: Additional literal prefixes to recognise, on
            top of the trees' own `extra_ignored_prefixes`.
        include_suggestions: Whether to attach typo suggestions (default True).
        include_ignored_in_suggestions: Whether exact-ignored names join the
            suggestion pool (default False). Requires *include_suggestions*.

    Returns:
        The unknown variables, sorted by name. Empty when every candidate is
        understood or out of scope.

    Raises:
        TypeError: If *include_suggestions* or *include_ignored_in_suggestions*
            is not a `bool`, an ignore iterable is a bare
            `str`/`bytes`/`bytearray` or holds a non-`str` item, *params* is
            not a `LoadParams` record, *environ* is not a `str`-keyed mapping,
            or *configs* is not an iterable of concrete `DotEnvConfig`
            subclasses.
        ValueError: If *include_ignored_in_suggestions* is True while
            *include_suggestions* is False, a hand-built *params* record still
            has unresolved (`None`) fields after explicit keyword overrides
            and *dotenv_layer* / *environ* promotions, or any other documented
            `inspect_env_vars()` argument contradiction occurs. All of these
            are raised before any dotfile is read.
        TypeAliasResolutionError: If a scanned field's annotation contains a
            type alias that cannot be expanded.
        FileNotFoundError: If the resolved `.env` directory does not exist.
        NotADirectoryError: If the resolved `.env` directory is not a directory.
        OSError: If reading a dotfile via
            `read_env_files(..., interpolate=False)` fails with an I/O error.
        UnicodeDecodeError: If a dotfile is not valid UTF-8. Propagates
            directly from `read_env_files(..., interpolate=False)`; its
            `object` attribute holds the raw file bytes, so callers that
            serialize exception objects for untrusted or non-UTF-8 files should
            avoid logging `repr(exc)` or pass a pre-parsed `dotenv_layer` or
            `read_dotfiles=False`.

    Example:
        ```python
        from dotenvmodel import find_unknown_env_vars

        for unknown in find_unknown_env_vars([AppConfig, WorkerConfig]):
            print(unknown.name, unknown.sources, unknown.suggestions)
        ```

    See Also:
        - [`inspect_env_vars`][dotenvmodel.diagnostics.inspect_env_vars]:
            The full recognized / ignored / unknown report this projects.
        - [`DotEnvConfig.extra_policy`][dotenvmodel.config.DotEnvConfig.extra_policy]:
            The same rules applied to one tree at load time.
    """
    return list(
        inspect_env_vars(
            configs,
            env=env,
            env_dir=env_dir,
            override=override,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
            params=params,
            environ=environ,
            dotenv_layer=dotenv_layer,
            extra_ignored_vars=extra_ignored_vars,
            extra_ignored_prefixes=extra_ignored_prefixes,
            include_suggestions=include_suggestions,
            include_ignored_in_suggestions=include_ignored_in_suggestions,
        ).unknown
    )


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
