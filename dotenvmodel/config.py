"""DotEnvConfig base class for configuration management."""

import builtins
import logging
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self, cast

from dotenvmodel._constants import LOGGER_NAME, SENSITIVE_MASK
from dotenvmodel._extra_policy import _check_strict_policy_scope
from dotenvmodel._field_pipeline import (
    _apply_overrides,
    _load_fields,
    _ProcessedField,
    _validate_override_targets,
)
from dotenvmodel._field_pipeline import (
    _process_field as _pipeline_process_field,
)
from dotenvmodel._hooks import _raise_collected
from dotenvmodel._overrides import (
    _RecordedOverrides,
    merge_override_updates,
    record_overrides,
    validated_overrides,
)
from dotenvmodel._schema import (
    FieldSpec,
    SectionPolicies,
    _resolve_parent_policies,
    env_schema,
    leaf_fields,
)
from dotenvmodel._sensitive_values import iter_secret_strings
from dotenvmodel._single_field import _load_field as _single_field_load_field
from dotenvmodel._staging import (
    _clear_detached_section_clones,
    _clear_staging_instance,
    _clone_nested_sections,
    _clone_staging_instance,
    _commit_staged_state,
)
from dotenvmodel.caching import (
    # _CacheEntry must be importable at runtime: the inherited
    # `_cached_entry: ClassVar["_CacheEntry | None"]` annotation is resolved
    # by typing.get_type_hints() on DotEnvConfig and every subclass, which
    # would raise NameError if the name lived only under TYPE_CHECKING.
    _CacheEntry,
    acquire_cached,
    begin_override,
    clear_cached,
    end_override,
    get_cached,
    has_cached,
)
from dotenvmodel.coercion import _is_sensitive_field
from dotenvmodel.exceptions import ValidationError
from dotenvmodel.fields import FieldInfo
from dotenvmodel.loading import (
    DotenvLayer,
    LoadParams,
    _interpolate,
    _require_bool,
    interpolate_value,
    read_env_files,
    resolve_load_params,
)
from dotenvmodel.metaclass import ConfigMeta
from dotenvmodel.types import is_sensitive_value

logger = logging.getLogger(LOGGER_NAME)

if TYPE_CHECKING:
    from dotenvmodel.describe.formatters import FieldDescription

# The layer that supplied a field's value. `"default"` covers every path where
# the field's own default (or `default_factory`) produced the value, including
# a blank external value falling back to it, so `fields_set` can exclude the
# fields no external source actually set.
FieldSource = Literal["environ", "dotenv", "dict", "override", "default"]


def _layer_for(params: LoadParams, environ: Mapping[str, str] | None = None) -> DotenvLayer:
    """Read the merged dotfile layer for *params*.

    Shared by ``load()``, ``reload()``, and ``load_field()``: all resolve the
    same layer from the same resolved parameters, differing only in their
    surrounding logging and bookkeeping. ``read_env_files()`` owns the
    ``read_dotfiles=False`` case, returning an empty layer without probing
    the filesystem.

    An explicit *environ* mapping is the `${VAR}` interpolation base in place
    of the process environment, so a hermetic single-field lookup never reads
    an ambient value through a dotfile reference. The cascade is read with
    interpolation off and its pre-interpolation text is resolved against the
    mapping here, which keeps ``values`` interpolated and ``raw_values``
    exactly as the files wrote them.
    """
    if environ is None:
        return read_env_files(params=params)
    layer = read_env_files(params=params, interpolate=False)
    if not layer.raw_values:
        return layer
    return replace(layer, values=_interpolate(layer.raw_values, environ=environ))


def _validate_dict_source(data: object) -> None:
    """Reject a `load_from_dict()` *data* argument that is not str-keyed and str-valued.

    Runs once at the public boundary, before any field resolution. Inside the
    field pipeline an absent mapping means "read `os.environ`" and a non-`str`
    value means "already typed by a `mode="before"` hook", so an unvalidated
    `data` would either fall through to the process environment, silently
    resolve field defaults, or crash with an error far from this boundary.
    Unlike `_validate_environ()`, `None` is not allowed: a dict load has no
    "default to the process environment" case. Reads *data* in place without
    copying or mutating it, and never echoes a key or value in a message,
    because the mapping may carry real secrets.

    Raises:
        TypeError: If *data* is not a `Mapping`, or a key or value is not a
            `str`. The message names only the offending type.
    """
    if not isinstance(data, Mapping):
        # No repr: the caller may have handed over a mapping of real values.
        raise TypeError(f"data must be a Mapping[str, str], got {type(data).__name__}")
    for key in data:
        if not isinstance(key, str):
            raise TypeError(f"data keys must be str, got {type(key).__name__}")
        value = data[key]
        if not isinstance(value, str):
            raise TypeError(f"data values must be str, got {type(value).__name__}")


class DotEnvConfig(metaclass=ConfigMeta):
    """Base class for type-safe environment configuration.

    Subclass this to define your configuration schema using type annotations
    and `Field()` descriptors. The metaclass automatically discovers fields,
    and `load()` reads from environment variables and `.env` files.

    When to use:
        - When you need type-safe configuration from environment variables
        - When you want automatic `.env` file loading with cascading
        - When you need validation constraints on config values
        - When you want IDE autocomplete and type checker support for config

    When NOT to use:
        - If you need configuration from YAML/TOML/JSON files (this library
          is specifically for environment variables and `.env` files)
        - If you need unions of two ordinary types (e.g., `str | int`).
          `T | None` works, and so does one scalar type paired with `Literal`
          sentinels (`int | Literal["auto"]`, `timedelta | Literal["never"] | None`)

    Class attributes:
        env_prefix: Prefix prepended to every field's environment variable
            name (default `""`, no prefix). Fields with an `alias` ignore it.
        strip_strings: Default strip mode for string-like and date fields
            (default `False`). When `True`, raw values of `str`/`SecretStr`/`date`
            (and their Optional forms and `str` subclasses) are whitespace-stripped
            before coercion. Per-field `Field(strip=...)` overrides this setting. A
            nested config section inherits it unless the nested class declares
            its own.
        url_unquote_secrets: Whether `SecretStr` values are URL-unquoted
            (default `True`). When `False`, percent-encoded secrets reach the
            field byte-for-byte. Per-field `Field(url_unquote=...)` overrides
            this setting, and a nested config section inherits it unless the
            nested class declares its own.
        interpolate_values: Whether `${VAR}` / `${VAR:-default}` references
            are resolved in dotfile values and in literal string defaults
            (default `True`). When `False`, those fields receive the text as
            written. Per-field `Field(interpolate=...)` overrides this
            setting, and a nested config section inherits it unless the nested
            class declares its own. Values from the process environment and
            `load_from_dict()` are never interpolated either way.
        allow_non_finite: Whether `float` and `Decimal` fields accept `NaN`,
            `+inf`, and `-inf` when they declare no `ge`/`le`/`gt`/`lt` bound
            (default `True`, the 1.x behaviour). Set it to `False` to require
            finite values across the class; per-field `Field(finite=True)`
            opts one field in and `Field(finite=False)` opts an unbounded
            field back out. A nested config section inherits this setting
            unless the nested class declares its own. A bounded numeric field
            always requires a finite value, regardless of this policy.
        env_selector_var: Absolute name of the process environment variable
            that selects the environment when `load()` gets no explicit `env`
            (default `None`). It wins over `ENV`, an empty value falls through,
            and `env_prefix` is never applied — like an alias. The resolved
            name is recorded in `LoadParams`, so a bare `reload()` keeps it.
        extra_policy: What to do with candidate keys selected for this load's
            unknown-key scan that no field in the config tree recognises (default
            `"ignore"`). `"warn"` logs one names-only warning per load;
            `"forbid"` raises an `UnknownFieldError` per key, aggregated like
            any other validation error. The root class's setting governs its
            whole nested tree, and whenever the scan includes the process
            environment (the default `extra_policy_scope="all"`), `warn` /
            `forbid` require either a non-empty root `env_prefix`, or an
            empty-prefix root container with at least one prefixed child
            section where every leaf sits under a prefixed section or
            declares a non-empty `alias`. Candidate scope compares
            case-insensitively, so a key whose case differs from a declared
            prefix (`app_port` under `APP_`) is still checked; the exact and
            prefix exemptions below stay literal and case-sensitive. On
            Windows the implicit process environment is matched to declared
            spellings the way `load()` reads it; dotfiles and dictionary
            loads stay case-sensitive on every platform.
        extra_policy_scope: Which sources the `extra_policy` scan checks
            (default `"all"`). `"all"` checks the process environment (when
            the load reads it) and the merged `.env` values; `"dotenv"`
            checks only the `.env` values, leaving ambient process variables
            out of the scan. Dictionary loads (`load_from_dict()`) are
            unchanged and check the caller's dict keys under either scope.
            Values are unaffected either way: with `read_environ=True`,
            process environment values, `override`, `${VAR}` interpolation,
            and field provenance load exactly as they do under `"all"`. This is what lets an unprefixed config enforce
            `warn`/`forbid` on its own dotfiles without the prefix scope an
            ambient scan requires. The root class's setting governs its whole
            load; a nested section's own value is inert until that section is
            loaded directly. `find_unknown_env_vars()` deliberately ignores
            it — that scan's sources are its own `read_environ` /
            `read_dotfiles` arguments.
        extra_ignored_vars: Exact environment variable names to exempt from
            the `extra_policy` scan (default `frozenset()`, no exemptions).
            Entries are used exactly as written — full, exact, and
            case-sensitive, with no prefixing, globs, stripping, or case
            folding — and accumulate across the nested config tree, so a
            nested section can exempt a variable in its own prefix. A name a
            real field already reads is harmless. The declaration itself
            never becomes a field and never appears in `describe()` output;
            a non-`frozenset` container, a non-`str` entry, or an
            empty/whitespace-only entry fails at class-definition time.
        extra_ignored_prefixes: Environment variable name prefixes to exempt
            from the `extra_policy` scan (default `frozenset()`, no
            exemptions), for variables an application shares its namespace
            with but does not model — a runtime toggle namespace such as
            `APP_FEATURE_` or an observability SDK's `APP_OTEL_`. A candidate
            is exempt when it starts with any entry, compared literally and
            case-sensitively: no globbing, case folding, or composition with
            `env_prefix`, and a nested section's entries accumulate into the
            root scan. The most specific prefix wins: an entry exempts a
            candidate only when it is at least as long, measured case-folded,
            as the longest declared `env_prefix` the candidate also matches,
            so a broad `APP_` cannot shadow a more-specific `APP_DB_` section
            while `APP_OTEL_` still covers its own namespace. Because a prefix
            exemption is not a namespace declaration, it never appears in
            `env_prefixes()`, `describe()`, or `generate_env_example()`, and it
            never supplies the prefix scope a strict `extra_policy` requires.
            Validation matches `extra_ignored_vars`: a `frozenset` of
            non-empty, non-whitespace strings, checked at class-definition
            time.

        Every knob above is a class variable (`ClassVar[...]`), not a field
        and not an instance attribute. Override one in a subclass with an
        unannotated assignment (`strip_strings = True`) or a matching
        `ClassVar[...]` annotation. The instance-attribute spelling
        (`strip_strings: bool = True`) still loads at runtime, but static type
        checkers now reject it as an incompatible override.

    Example:
        ```python
        class AppConfig(DotEnvConfig):
            env_prefix = "APP_"
            strip_strings = True

            # Required fields
            database_url: str = Field()
            api_key: str = Required

            # Optional with defaults
            debug: bool = Field(default=False)
            port: int = Field(default=8000, ge=1, le=65535)

            # With validation
            pool_size: int = Field(default=10, ge=1, le=100)

            # Opt out of the class-level stripping for this field
            literal: str = Field(strip=False)

        # Load configuration
        config = AppConfig.load(env="dev")
        print(config.database_url)
        ```

    See Also:
        - [`Field`][dotenvmodel.fields.Field]: For defining field constraints and defaults.
        - [`load`][dotenvmodel.config.DotEnvConfig.load]: For loading from environment.
        - [`load_from_dict`][dotenvmodel.config.DotEnvConfig.load_from_dict]: For testing.
    """

    _fields: builtins.dict[str, tuple[Any, FieldInfo]]
    # Names of this class's own fields whose declaration the metaclass could not
    # validate because their type aliases did not resolve yet. The load path
    # re-runs the declaration guards once they do; see
    # `metaclass._reject_deferred_declaration`.
    _deferred_declaration_fields: ClassVar[frozenset[str]] = frozenset()
    _loaded: bool = False
    # Load provenance: direct leaf field name -> the layer that supplied its
    # value. None until a load commits (bare instances and instances whose
    # load is still running). Replaced wholesale per load, never mutated, so
    # the read-only view and reload staging stay consistent, and so pickling
    # stays a plain dict copy.
    _field_sources: builtins.dict[str, FieldSource] | None = None
    # The environment variable name that supplied each leaf's value, mirroring
    # `_field_sources`: the exact alias that won for an externally sourced
    # value, or None when a default, an override, or a bare Python field-name
    # dict fallback produced it. Replaced wholesale per load beside
    # `_field_sources`, so both maps always carry the same keys. It stores
    # names only, never values, so it stays a plain picklable dict.
    _field_env_vars: builtins.dict[str, str | None] | None = None
    # Resolved load settings from the most recent load()/reload(), installed
    # before post_load() runs so the hook can read them; None until an
    # environment load succeeds. Every nested section carries the same record,
    # so a direct section reload() replays the root's settings. load_from_dict()
    # records nothing, because a dict load has no environment parameters to
    # record, so loaded_with() raises for its instances.
    _load_params: LoadParams | None = None
    # The override tree the last successful load()/reload()/with_overrides()
    # applied, so a bare reload() replays it. None whenever no overrides (or an
    # empty mapping) were applied, which keeps override-free instances plain
    # picklable objects. See _RecordedOverrides for the secret-safety contract.
    _load_overrides: _RecordedOverrides | None = None
    # Whether the load that produced this instance read the process environment.
    # Every nested section records it too, so a direct with_overrides() call on
    # that section resolves blank-value default templates under the same policy.
    _read_environ: bool = True
    # Enclosing section class chain (outermost first) when this instance was
    # loaded as a nested section; empty for root/standalone instances. Re-folded
    # on reload() so direct nested reloads observe ancestor policy changes,
    # matching a root reload().
    _parent_section_chain: "tuple[type[DotEnvConfig], ...]" = ()
    # Whether the field this instance was loaded for is declared
    # `Field(sensitive=True)`. Set by the load that populated the instance,
    # monotonic (a nested mount can add sensitivity but never remove it), and
    # copied with the rest of the instance state by reload(), with_overrides(),
    # and pickle. An instance extracted from a sensitive mount (`app.creds`) or
    # grafted onto another config keeps masking that mount's values on repr(),
    # iter_sensitive_values(), reload(), and with_overrides().
    _inherited_sensitive: bool = False
    # Bare annotation only — no assignment. An actual `= None` here would
    # place a real entry in DotEnvConfig.__dict__, making has_cached() treat
    # the base class as already-cached and letting reset_cached() delete the
    # class-body default (an irreversible process-wide mutation). The
    # annotation alone gives type checkers the declaration without a runtime
    # entry; per-subclass entries are set by the caching module.
    _cached_entry: ClassVar["_CacheEntry | None"]
    # Class-level knobs: class state, never environment-backed fields. A
    # subclass overrides one with an unannotated assignment or a matching
    # `ClassVar[...]`; the metaclass's `_CLASS_SETTINGS` keeps both spellings
    # out of the field map.
    env_prefix: ClassVar[str] = ""
    strip_strings: ClassVar[bool] = False
    # Class-level defaults for the per-field value-fidelity options; resolved
    # per section at load time, with nested sections inheriting from their
    # enclosing section unless overridden on the nested class or an
    # intermediate base/mixin.
    url_unquote_secrets: ClassVar[bool] = True
    interpolate_values: ClassVar[bool] = True
    # Whether unbounded float/Decimal fields may hold NaN and signed
    # infinities. Inherited by nested sections like the other processing
    # policies; per-field Field(finite=...) wins.
    allow_non_finite: ClassVar[bool] = True
    # Absolute name of the variable that selects the environment (no prefix);
    # consulted only when load() receives no explicit env.
    env_selector_var: ClassVar[str | None] = None
    # Unknown-key policy for this class's load; the root class's value governs
    # its whole nested tree. Candidate scope compares case-insensitively while
    # the exact and prefix exemptions below stay literal.
    extra_policy: ClassVar[Literal["ignore", "warn", "forbid"]] = "ignore"
    # Which sources the extra_policy scan checks. "all" (the default) checks
    # the process environment and the dotfiles; "dotenv" checks only the
    # dotfiles, so an unprefixed config can keep read_environ=True and still
    # enforce a strict policy on its own .env files. The root class's setting
    # governs its whole load, and it never changes which sources supply values.
    extra_policy_scope: ClassVar[Literal["all", "dotenv"]] = "all"
    # Exact env var names exempted from the extra_policy scan. Used as written
    # (full, exact, case-sensitive) and accumulated across the nested tree;
    # the metaclass validates the declaration at class-definition time.
    extra_ignored_vars: ClassVar[frozenset[str]] = frozenset()
    # Env var name prefixes exempted from the extra_policy scan. Matching is a
    # literal, case-sensitive `startswith` accumulated across the nested tree,
    # resolved by the longest matching declared prefix (lengths compared
    # case-folded): a broad entry never hides a more-specific nested section.
    # An exemption only — it never supplies prefix scope and never advertises a
    # namespace through env_prefixes()/describe().
    extra_ignored_prefixes: ClassVar[frozenset[str]] = frozenset()
    # How long a `cached()` singleton stays usable before the next `cached()`
    # call refreshes it: None (the default) never expires, a `timedelta` or a
    # positive number of seconds bounds the instance's lifetime. Read from the
    # monotonic clock, so a wall-clock jump cannot expire or rejuvenate it, and
    # validated at class-definition time and again before each population. It
    # is class state, not an environment-backed field.
    cached_ttl: ClassVar[float | timedelta | None] = None

    def _process_field(
        self,
        field_name: str,
        field_type: type,
        field_info: FieldInfo,
        raw_value: str | None,
        env_var_name: str,
        *,
        raw_source: FieldSource,
        env_source: Mapping[str, str] | None = None,
        validate: bool = True,
        require_explicit: bool = False,
        dotenv_layer: DotenvLayer | None = None,
        override: bool = False,
        read_environ: bool,
        environ: Mapping[str, str] | None = None,
        section_policies: SectionPolicies,
        parent_section_chain: "tuple[type[DotEnvConfig], ...]",
        section_ancestors: "tuple[type[DotEnvConfig], ...]",
        nested_overrides: Mapping[str, object] | None = None,
        path_base_dir: Path | None,
    ) -> _ProcessedField:
        """Forward to the field pipeline with this module's live interpolator.

        Kept on the config class as the one narrow adapter between this facade
        and `dotenvmodel._field_pipeline`: the free pipeline takes its
        interpolator explicitly, so reading `interpolate_value` here on every
        call keeps `dotenvmodel.config.interpolate_value` the single patch
        point for `${VAR}` default-template resolution while the pipeline
        itself never imports this module at runtime. The full contract lives in
        `_field_pipeline._process_field()`.
        """
        return _pipeline_process_field(
            self,
            field_name,
            field_type,
            field_info,
            raw_value,
            env_var_name,
            interpolate=interpolate_value,
            raw_source=raw_source,
            env_source=env_source,
            validate=validate,
            require_explicit=require_explicit,
            dotenv_layer=dotenv_layer,
            override=override,
            read_environ=read_environ,
            environ=environ,
            section_policies=section_policies,
            parent_section_chain=parent_section_chain,
            section_ancestors=section_ancestors,
            nested_overrides=nested_overrides,
            path_base_dir=path_base_dir,
        )

    @property
    def is_loaded(self) -> bool:
        """Whether this instance's fields were resolved from a load.

        `False` on a bare `Config()`, `True` after `load()`,
        `load_from_dict()`, a successful `reload()`, or `with_overrides()` —
        including a nested `DotEnvConfig` section instance, which reports its
        own load state rather than inheriting the root's.
        """
        return bool(self._loaded)

    @property
    def field_sources(self) -> Mapping[str, FieldSource]:
        """Read-only map of this instance's leaf field names to their source.

        Leaf-local: only the direct fields of this instance appear, never a
        nested section container field — a loaded section publishes its own
        map. Each source is the layer that supplied the value: `"environ"`,
        `"dotenv"`, or `"dict"`; `"override"` for an explicit override; or
        `"default"` when the field's own default (or `default_factory`) was
        used, including a blank external value that fell back to it. Empty
        on an unloaded instance.

        `field_env_vars` reports the exact env-var name behind each entry that
        had one, and always carries the same keys as this map.
        """
        return MappingProxyType(self._field_sources or {})

    @property
    def field_env_vars(self) -> Mapping[str, str | None]:
        """Read-only map of this instance's leaf field names to the winning env var.

        Leaf-local like `field_sources`: the keys are exactly the same, and a
        nested section container field never appears; the loaded section
        publishes its own map. Each value is the exact environment variable
        name that supplied the field: the matched alias in the winning layer
        for an `"environ"` or `"dotenv"` source, or the alias matched in the
        dict for a `"dict"` source. It is `None` whenever the value did not
        come from an environment variable name: `"default"` (including a
        blank external value that fell back to the default), `"override"`, and
        a `load_from_dict()` value matched by the bare Python field name rather
        than one of the field's aliases.

        Only names are recorded, never the values, so the map is safe to log
        and survives `pickle` alongside the rest of the instance state. Empty
        on an unloaded instance.

        This is runtime provenance for one loaded instance. The schema aliases
        a field, and therefore a future load, could read live on
        `FieldDescription.env_vars` (see `describe_fields()`).
        """
        return MappingProxyType(self._field_env_vars or {})

    @property
    def fields_set(self) -> frozenset[str]:
        """Leaf field names an external source supplied, derived from `field_sources`.

        Excludes fields whose source is `"default"`, so it names exactly the
        fields carrying a value someone else provided. Empty on an unloaded
        instance.
        """
        return frozenset(
            name for name, source in (self._field_sources or {}).items() if source != "default"
        )

    @classmethod
    def load(
        cls,
        env: str | None = None,
        *,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
        overrides: Mapping[str, object] | None = None,
    ) -> Self:
        """Load configuration from environment variables and .env files.

        Each field is resolved across three layers; the process environment
        is never written (and the first layer can be turned off entirely
        with `read_environ=False`, leaving the merged dotfile cascade and
        field defaults):

        - default (`override=False`): process environment -> merged dotfile cascade -> field default
        - `override=True` (opt-in): merged dotfile cascade -> process environment -> field default
        - `read_environ=False`: merged dotfile cascade -> field default
          (`override` becomes moot — there is no process-env layer to
          promote or demote)

        The dotfile cascade (`.env`, `.env.local`, `.env.{env}`,
        `.env.{env}.local`) is merged once per load with later files
        winning, then the override policy is applied once against the
        whole merged layer. Layer precedence is presence-based: a key present
        in the winning layer (even as `""` or whitespace-only) masks lower
        external layers rather than falling through to them, after which an
        empty or whitespace-only value on a non-`Optional` non-string scalar
        falls back to the field default (or raises `MissingFieldError` if
        required), and an `Optional` one resolves to `None`. `Enum`,
        `IntEnum`, and `Literal` fields match their members before any
        blank-value handling, so an explicitly declared `""` or
        whitespace-only member still wins; a value that matches no member is
        unset like the scalars above, so a defaulted non-`Optional` field
        resolves its default, a required one raises `TypeCoercionError`, and an
        `Optional` one keeps its own blank-value behaviour (empty becomes
        `None`, whitespace-only is rejected unless stripping empties it).
        String-like fields retain their configured stripping, collections
        retain their item/pair parsing, and `Json[list]`/`Json[dict]` keep
        their declared shape.

        Every parameter follows explicit argument > environment variable > default:

        | Parameter | Env var | Default |
        |---|---|---|
        | `env` | `ENV` | `"dev"` |
        | `env_dir` | `DOTENV_DIR` | `Path.cwd()` |
        | `override` | `DOTENV_OVERRIDE` | `False` |
        | `read_dotfiles` | `DOTENV_READ_DOTFILES` | `True` |
        | `read_environ` | `DOTENV_READ_ENVIRON` | `True` |
        | `load_local` | `DOTENV_LOAD_LOCAL` | `False` when the resolved env is `"test"`, else `True` |

        The environment name has one tier above `ENV`: when `env` is None and
        the class sets `env_selector_var`, that variable's non-empty value is
        used; an empty value falls through to `ENV`, then to `"dev"`. An
        explicit `env` always wins. The selector name is absolute
        (`env_prefix` is not applied) and is read from the process
        environment even with `read_environ=False` — it is load-control
        configuration, not a field value.

        `overrides` adds a layer above all three: `overrides > process
        environment / dotfile cascade > field default`, whatever `override`
        and `read_environ` resolve to. Keys are Python field names; a nested
        section takes a nested mapping and only the fields it names are
        overridden, so `{"db": {"port": 5433}}` leaves `db.host` resolving
        from the cascade with its own provenance. The override tree is
        validated before any dotfile is read, so an unknown key or wrong
        container type raises `ValueError` / `TypeError` even when `env_dir`
        does not exist. A value is either an exact `str`, which takes the full
        raw-string pipeline, or an already-typed value adopted strictly (see
        [`with_overrides()`][dotenvmodel.config.DotEnvConfig.with_overrides]
        for the value contract). The applied tree is recorded on the instance
        and replayed by a bare `reload()`;
        `reload(overrides={})` clears it.

        When to use:
            - In application startup to load config from the environment
            - When you want automatic `.env` file cascading
            - When you need validated, type-safe configuration

        When NOT to use:
            - In tests: use `load_from_dict()` instead for deterministic test data
            - If you already have values in a dict: use `load_from_dict()`

        Args:
            env: Environment name (e.g., "dev", "prod", "test"). If None, reads
                the class's `env_selector_var` (when set) and then the `ENV`
                environment variable, defaulting to "dev"
            override: If True, .env file values take precedence over existing
                environment variables. If False or None-without-`DOTENV_OVERRIDE`
                (the default), existing environment variables take precedence
                over .env files
            env_dir: Custom base directory for .env files — a `str` is
                accepted and converted to a `Path`. If None, uses
                the `DOTENV_DIR` environment variable or current working directory
            read_dotfiles: If False, skip the .env cascade entirely — no files
                are probed, no `No .env files found` message is logged, and a
                missing `env_dir` does not raise; fields resolve from the
                process environment and defaults only (`override` becomes moot)
            read_environ: If False, `os.environ` is excluded as a value source:
                per-field lookup resolves from the dotfile cascade and defaults
                only (in both override modes — `override` becomes moot), and
                `${VAR}` interpolation bases (file values and string defaults)
                resolve against the merged dotfile values alone. The knob
                channel itself (`ENV`, `env_selector_var`, `DOTENV_DIR`,
                `DOTENV_OVERRIDE`, `DOTENV_READ_DOTFILES`,
                `DOTENV_READ_ENVIRON`, `DOTENV_LOAD_LOCAL`) still resolves from
                `os.environ` — `read_environ` excludes it as a value source only
            load_local: If False, `.env.local` and `.env.{env}.local` are not
                read in any environment. If None, `DOTENV_LOAD_LOCAL` applies,
                else the default: skip `.local` files only when the resolved
                env is "test" (case-insensitive) — extending the
                Next.js/dotenv-flow rule, which skips only `.env.local` in
                test, to all `.local` files, because a gitignored
                `.env.test.local` must not decide test outcomes either;
                `.env.{env}` itself, e.g. `.env.test`, is still read
            overrides: Partial programmatic overrides layered above the
                environment/dotfile cascade and the field defaults. Keys are
                Python field names (never environment variable names or dotted
                paths); a nested section takes a nested mapping and only the
                fields it names are overridden. Validated before any dotfile is
                read, so a malformed tree fails even when `env_dir` is missing.
                Applied values record `"override"` as their source (or
                `"default"` when a blank value falls back to the field
                default) and carry no winning env-var name in
                `field_env_vars`. Recorded on the instance for a bare
                `reload()` to replay; `reload(overrides={})` clears them.

        Returns:
            Instance of the config class with all fields populated and validated

        Raises:
            TypeError: If `overrides` is not a mapping, a nested section is
                overridden with a non-mapping, or `override`,
                `read_dotfiles`, `read_environ`, or `load_local` is neither a
                `bool` nor `None`. Boolean options are checked before any
                file I/O.
            MissingFieldError: If a required field is not set in any source
            TypeCoercionError: If a value cannot be coerced to the field type
            ConstraintViolationError: If a value fails validation constraints
            UnknownFieldError: If `extra_policy="forbid"` finds an unknown key
            MultipleValidationErrors: If multiple validation errors are collected
            FileNotFoundError: If dotfiles are read (read_dotfiles is not
                False) and the resolved env_dir doesn't exist
            NotADirectoryError: If dotfiles are read and the resolved env_dir
                exists but is not a directory (e.g. pointed at a `.env` file
                rather than its parent directory)
            ValueError: If `env` contains invalid characters (path traversal
                protection), if an override key names no field of the section
                it applies to (an unknown name, a dotted path such as
                `"db.port"`, or an environment variable name), or if
                `extra_policy` is `"warn"`/`"forbid"`, the default
                `extra_policy_scope="all"` scans the process environment, and
                no prefix scope covers every leaf:
                the root class has no `env_prefix` and the tree declares no
                nested `env_prefix` (or some leaf would still read an
                unprefixed, unaliased variable).

        Note:
            `load()` never mutates `os.environ`. Code that wants dotfile
            values injected into the process environment can opt in with
            [`DotenvLayer.export_to_environ()`][dotenvmodel.loading.DotenvLayer.export_to_environ]
            on a layer from `read_env_files()`, or call python-dotenv's
            `load_dotenv()` directly.

            A config that recorded `overrides` refuses to be pickled until
            `reload(overrides={})` clears them, because the snapshot retains
            caller-supplied values that may hold secrets (see `SECURITY.md`).

        Example:
            ```python
            # Auto-detect environment from ENV variable
            config = Config.load()

            # Explicit environment
            config = Config.load(env="prod")

            # Opt in: dotfiles beat the process environment
            config = Config.load(override=True)

            # Custom .env file location
            from pathlib import Path
            config = Config.load(env_dir=Path("/app/config"))

            # Layer programmatic overrides above the environment cascade
            config = Config.load(overrides={"debug": True, "db": {"port": 5433}})
            ```

        See Also:
            - [`reload`][dotenvmodel.config.DotEnvConfig.reload]: Reload after env changes.
            - [`load_from_dict`][dotenvmodel.config.DotEnvConfig.load_from_dict]: For testing.
        """
        logger.info(f"Loading {cls.__name__} configuration")

        # Validate the override tree before resolve_load_params() and before any
        # dotfile is read, so a malformed tree fails the same way whatever the
        # environment looks like.
        overrides = validated_overrides(cls, overrides, subject="load()")

        params = resolve_load_params(
            env,
            env_selector_var=cls.env_selector_var,
            override=override,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
        )
        # Build a strict load's schema before any file I/O, rejecting an
        # unscoped ambient scan before every process variable can look unknown.
        # The unknown-key scan below reuses the schema instead of walking again.
        root_schema = _check_strict_policy_scope(cls, read_environ=params.read_environ)
        dotenv_layer = _layer_for(params)

        instance = cls()
        logger.debug(f"Processing {len(cls._fields)} field(s)")
        # Record the applied overrides and the resolved parameters before the
        # fields load, matching how the provenance maps and `_loaded` are
        # committed before post_load() runs. `post_load()` can therefore read
        # this load's parameters through loaded_with(). A failed load discards
        # `instance`, so the premature assignment is never observable.
        instance._load_overrides = record_overrides(cls, overrides)
        instance._load_params = params

        _load_fields(
            instance,
            None,
            dotenv_layer=dotenv_layer,
            override=params.override,
            read_environ=params.read_environ,
            is_root=True,
            root_schema=root_schema,
            overrides=overrides,
            path_base_dir=params.env_dir,
        )

        logger.info(f"{cls.__name__} configuration loaded successfully")
        logger.debug(f"Loaded fields: {', '.join(cls._fields.keys())}")

        return instance

    def loaded_with(self) -> LoadParams:
        """The resolved `LoadParams` this instance was last loaded with.

        `reload()` uses it to repeat a load without restating its arguments — so a SIGHUP
        handler calling `reload()` with no arguments keeps the original precedence,
        file-discovery, and environ-reading settings rather than silently reverting to the
        defaults.
        `cached()`'s warm path uses it to tell a caller who agrees with how the cache was
        built from one who disagrees.

        Exposed rather than read field-by-field so there is one definition of "how was this
        loaded", and callers outside this class do not reach into private attributes.
        Values reflect the most recent `reload()`, not only the original `load()`; the
        recorded values are the *resolved* ones (booleans never `None`, `env_dir` the
        resolved base directory), so a bare `reload()` is stable across cwd changes.

        Available inside `post_load()` too: a root config and every nested section
        report the `LoadParams` of the load that is running, already on `load()` and
        on the new record during `reload()`. That lets a hook pick behaviour from the
        selected environment or file settings without re-deriving them, for example to
        apply a role-specific default when `loaded_with().env == "prod"`.

        An instance built by `load_from_dict()` has no environment load behind it, so
        calling `loaded_with()` on it, including from its `post_load()`, raises the same
        `RuntimeError` callers see outside a load. A later `reload()` records the
        parameters it resolves, and a nested section inherits the root's record.

        Raises:
            RuntimeError: If the instance was never loaded from the
                environment — instances from `load_from_dict()` or bare
                construction have no recorded parameters.
        """
        if self._load_params is None:
            raise RuntimeError(
                f"{type(self).__name__} instance was never loaded from the "
                "environment; loaded_with() is only available after "
                "load()/reload()/cached()."
            )
        return self._load_params

    def reload(
        self,
        env: str | None = None,
        *,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
        overrides: Mapping[str, object] | None = None,
    ) -> Self:
        """Reload configuration from environment variables and .env files.

        This method reloads all fields from the environment, allowing you to
        pick up changes to environment variables or .env files without creating
        a new instance.

        When to use:
            - After receiving a SIGHUP signal to hot-reload configuration
            - After programmatically changing environment variables
            - When switching environments at runtime (e.g., dev to prod)

        By default, this repeats the same six resolved parameters (env,
        override, env_dir, read_dotfiles, read_environ, load_local) recorded
        by the original `load()` — the recorded values win over the `DOTENV_*`
        env-var tier, so a bare `reload()` never silently changes behavior.
        You can override any of them by passing new values. An instance
        loaded via `load_from_dict()` has nothing recorded; its `reload()`
        resolves all six from the tiers.

        A bare `reload()` also replays the overrides recorded by the last
        successful `load(..., overrides=...)`, `reload(..., overrides=...)`,
        or `with_overrides()`, matching how it replays the six parameters — so
        a layered load stays layered across a hot reload. Passing `overrides`
        replaces that tree atomically on success;
        `reload(overrides={})` clears it and reloads strictly from the
        environment cascade and defaults (restoring pickleability), and a
        failed reload keeps the previously recorded overrides.

        Reloading instance state is exception-atomic: every field, nested
        section, `extra_policy` check, `@field_validator`, and `post_load()`
        runs against an isolated staging clone. Only after all of them
        succeed is this instance's attribute state (`__dict__` plus any
        `__slots__` bindings) replaced together with its `loaded_with()`
        parameters. A failed `reload()` therefore leaves the values, custom
        attributes, slots, and load parameters this instance already held
        exactly as they were — the raised error is the only effect on this
        instance's own bindings.

        Boundaries worth knowing. Both instance-bound `@field_validator`
        methods and `post_load()` execute against the temporary staging clone
        during `reload()`, not this instance, and the staging clone's
        attributes are cleared once `reload()` completes. Hooks must therefore
        not retain or publish `self` or bound methods of `self` in external
        registries, caches, or callbacks — register the instance after
        `load()`/`reload()` returns instead. The clone is shallow, so in-place
        mutation of a *shared* object made while a hook runs is not rolled
        back — that covers a shared custom attribute, a shared slot value, and
        a `default_factory` that deliberately returns a shared object (apart
        from a Path-containing collection rebuilt during default finalization).
        External side effects (I/O, registries, caches
        outside the config) are never rolled back either. And `reload()` is
        not thread-safe: other threads reading the instance concurrently are
        not synchronized with the state replacement.

        Args:
            env: Environment name (e.g., "dev", "prod", "test"). If None, uses
                the env from the original load() call
            override: If True, .env file values take precedence over existing
                environment variables. If None, uses the override value from
                the original load() call
            env_dir: Custom base directory for .env files — a `str` is
                accepted and converted to a `Path`. If None, uses the
                env_dir from the original load() call
            read_dotfiles: If False, skip the .env cascade entirely (see
                `load()`). If None, uses the value from the original load() call
            read_environ: If False, exclude `os.environ` as a value source
                (see `load()`). If None, uses the value from the original
                load() call
            load_local: Whether to include `.local` files (see `load()`).
                If None, uses the value from the original load() call
            overrides: Overrides for this reload, with the same contract as
                `load(overrides=...)`. None replays the overrides already
                recorded on the instance; `{}` clears them; any other mapping
                replaces the recorded tree once the reload succeeds. Validated
                before any dotfile is read.

        Returns:
            Self (the same instance with reloaded values, useful for method chaining)

        Raises:
            TypeError: If `overrides` is not a mapping, a nested section is
                overridden with a non-mapping, or `override`,
                `read_dotfiles`, `read_environ`, or `load_local` is neither a
                `bool` nor `None`. Boolean options are checked before any
                file I/O or state mutation.
            MissingFieldError: If a required field is not set after reload
            TypeCoercionError: If a value cannot be coerced after reload
            ConstraintViolationError: If a value fails validation after reload
            UnknownFieldError: If `extra_policy="forbid"` finds an unknown key
            MultipleValidationErrors: If multiple validation errors are collected
            ValueError: If an override key names no field of the section it
                applies to (see `load()`), or if `extra_policy` is
                `"warn"`/`"forbid"`, the default `extra_policy_scope="all"`
                scans the process environment, and no prefix scope covers every
                leaf (see `load()`)

        Example:
            ```python
            config = AppConfig.load(env="dev", override=True)

            # ... later, environment variables change ...
            import os
            os.environ["PORT"] = "9000"

            # Reload picks up the new value, keeping env="dev" and override=True
            config.reload()
            print(config.port)  # 9000

            # Or reload with different parameters
            config.reload(env="prod")  # Switch to prod environment

            # Layer an override for this and every later bare reload
            config.reload(overrides={"debug": True})

            # Drop the recorded overrides and reload from the cascade alone
            config.reload(overrides={})
            ```

        See Also:
            - [`load`][dotenvmodel.config.DotEnvConfig.load]: Initial loading.
        """
        logger.info(f"Reloading {self.__class__.__name__} configuration")

        if overrides is None:
            # A bare reload replays what the last load applied, matching how the
            # six LoadParams are replayed. An explicit {} clears the record, so
            # check for None rather than for emptiness here.
            recorded_overrides = self._load_overrides
            applied_overrides = (
                recorded_overrides.values() if recorded_overrides is not None else None
            )
        else:
            # Validate before resolve_load_params() and any dotfile read, so a
            # malformed tree fails fast and leaves the recorded overrides as
            # they were.
            applied_overrides = validated_overrides(self.__class__, overrides, subject="reload()")
            recorded_overrides = record_overrides(self.__class__, applied_overrides)

        recorded = self._load_params
        if recorded is not None:
            env = recorded.env if env is None else env
            override = recorded.override if override is None else override
            env_dir = recorded.env_dir if env_dir is None else env_dir
            read_dotfiles = recorded.read_dotfiles if read_dotfiles is None else read_dotfiles
            read_environ = recorded.read_environ if read_environ is None else read_environ
            load_local = recorded.load_local if load_local is None else load_local

        params = resolve_load_params(
            env,
            env_selector_var=self.__class__.env_selector_var,
            override=override,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
        )
        root_schema = _check_strict_policy_scope(self.__class__, read_environ=params.read_environ)
        dotenv_layer = _layer_for(params)

        logger.debug(f"Reloading {len(self._fields)} field(s)")
        parent_policies = _resolve_parent_policies(self._parent_section_chain)
        staging = _clone_staging_instance(self)
        try:
            # Commit the staged records before loading so post_load() sees the
            # same load state a successful reload will publish, including this
            # reload's parameters through loaded_with().
            staging._load_overrides = recorded_overrides
            staging._load_params = params
            _load_fields(
                staging,
                None,
                dotenv_layer=dotenv_layer,
                override=params.override,
                read_environ=params.read_environ,
                is_root=True,
                root_schema=root_schema,
                parent_policies=parent_policies,
                parent_section_chain=self._parent_section_chain,
                overrides=applied_overrides,
                inherited_sensitive=self._inherited_sensitive,
                path_base_dir=params.env_dir,
            )
            # Loading, validation, and post_load() all ran against the staging
            # clone, which also carries the staged load state (`_loaded`, both
            # provenance maps, the recorded overrides, and the load
            # parameters); any failure above left this instance untouched.
            _commit_staged_state(self, staging)
        finally:
            _clear_staging_instance(staging)

        logger.info(f"{self.__class__.__name__} configuration reloaded successfully")
        logger.debug(f"Reloaded fields: {', '.join(self._fields.keys())}")

        return self

    def with_overrides(
        self,
        overrides: Mapping[str, object] | None = None,
        /,
        *,
        validate: bool = True,
        **updates: object,
    ) -> Self:
        """Return an independent copy of this loaded config with selective overrides.

        The copy is built the same way a load is: an overridden field goes
        through the normal coercion, constraint, validator, and sensitive-value
        handling, and its provenance becomes `"override"` with no env-var name
        in `field_env_vars`. Every field that was not overridden keeps the
        value, the `field_sources` entry, and the `field_env_vars` entry it
        already had, and its `after` hooks are not re-run. `self` and every
        nested section of `self` are never mutated — the copy owns its own
        sections, so a `post_load()` hook on the copy cannot write back into
        the source by assigning to it.

        When to use:
            - Building a derived config from an already-loaded one (a worker
              config with a different pool size, a test variant of production
              settings)
            - Producing an isolated copy a `cached_override()` block can install

        When NOT to use:
            - On an instance that is not loaded: a bare `Config()` has no
              values to copy, so this fails closed with `RuntimeError`.
            - To pick up changed environment variables or dotfiles: use
              `reload()`.

        Override keys are **Python field names**, never environment variable
        names or dotted paths. A nested `DotEnvConfig` section is overridden
        with a nested mapping, so a partial section override merges with the
        section's existing values::

            config.with_overrides({"db": {"port": 5433}}, debug=True)

        An override value is either an exact `str` or an already-typed value:

        - An exact `str` takes the raw-string pipeline: `mode="before"`
          hooks, the built-in strip, URL unquoting, coercion, the blank-value
          default fallback, built-in constraints (when *validate*), the inline
          `Field(validator=...)`, and `mode="after"` hooks — with the owning
          section's inherited policies applied and no dotfile read. A `str`
          subclass such as `StrEnum` or a DSN is **not** an exact `str`.
        - Any other value must already match the declared type. It is adopted
          strictly rather than re-parsed: a `SecretStr`/`BaseDsn` stays wrapped
          (never unwrapped to plaintext), a `bool` never satisfies an
          `int`/`float`/`Decimal` field, `None` is valid only for an
          `Optional[...]` field, a typed `Path` honours the field's path
          options (`resolve_path`, `resolve_relative_to`, `require_exists`,
          `require_file`, `require_dir`), and parameterized
          collections (`list`, `set`, `frozenset`, `tuple`, `dict`) are adopted
          element by element into fresh containers — so `list[SecretStr]`
          rejects unwrapped plaintext and the caller cannot mutate the config
          by mutating the containers it passed in.

        Both forms then run the inline `Field(validator=...)` and
        `mode="after"` hooks, even with `validate=False`, exactly like a load.
        Only overridden fields are validated; untouched fields are never
        re-validated. Sensitive fields mask their value in every coercion,
        path, constraint, and validator error and detach the exception chain.

        Provenance and load state are committed before `post_load()` runs, so
        the hook sees the updated `is_loaded`, `fields_set`, `field_sources`,
        and `field_env_vars`. `post_load()` runs bottom-up: first on each changed
        nested section whose own subtree reported no failure, then on the root
        when no failure was reported anywhere. A nested section with no override
        in its subtree does not re-run its hook. `loaded_with()` is preserved on
        the copy (and still raises for an instance created by
        `load_from_dict()`).

        Every failure is reported together, the way `load()` reports its own.
        One invalid value raises its specific `ValidationError` subclass
        directly; several invalid overrides, across sibling fields, nested
        sections, an optional section activation, or the `post_load()` hooks of
        branches that changed, are collected in traversal order and raised as
        `MultipleValidationErrors`, so one call surfaces every mistake instead
        of hiding all but the first. A branch whose own fields or descendants
        failed does not run its `post_load()`, because a cross-field check must
        see a section that loaded cleanly; an unaffected sibling branch with
        overrides still runs its hook and contributes the errors it raises or
        returns. The copy is discarded on any failure and leaves the source,
        its nested sections, its provenance maps, and its recorded overrides
        exactly as they were; as with `reload()`, external side effects a hook
        already performed are not rolled back. An exception from a hook that is
        neither a `ValidationError` nor a `MultipleValidationErrors` propagates
        immediately rather than joining the aggregate.

        Structural mistakes already present at call time are rejected before
        the copy exists: an unknown key, a dotted path, an environment variable
        name, a non-mapping nested override, or an override that targets a
        nested section which is deleted, replaced, or never loaded raises
        `TypeError` or `ValueError` before anything is cloned or coerced. A
        leaf hook that subsequently deletes or replaces a targeted section
        fails at that target with the same structural error. Neither kind
        appears inside `MultipleValidationErrors`.

        Note:
            The copy is independent for its declared fields and for every nested
            section, including mutable field containers that a `post_load()` hook
            changes in place. Custom attributes set outside the field schema are
            shared shallowly. A hook that mutates such an attribute in place
            therefore also changes the source; assign a new attribute value
            instead when the source must keep its own. Unlike `reload()`'s
            discarded temporary staging clone, a derived copy returned by
            `with_overrides()` remains live alongside the source (both at the
            root and on any retained nested sections), so avoid attaching
            resources owned by `__del__` or `weakref.finalize` to configs you
            derive via `with_overrides()` — collecting either instance can
            invoke the finalizer on the shared resource while the other is
            still in use.

            The copy also records the applied overrides (and each changed nested
            section records its own subtree), layered over any the source
            already recorded, so `copy.reload()` — or a direct
            `copy.<section>.reload()` — keeps them instead of dropping back to
            the environment cascade. Clear them with `reload(overrides={})`,
            which also restores pickleability — the recorded values may hold
            secrets, so a config holding them refuses to be pickled (see
            `SECURITY.md`).

            Because `post_load()` re-runs on the cloned copy (and on each
            changed nested section), hooks that delete or replace attributes on
            `self` should be idempotent if `with_overrides()` will be called on
            the loaded instance.

        Args:
            overrides: Positional-only mapping of field name to override value.
                Positional-only so fields literally named `overrides` or
                `validate` are set through the mapping instead of shadowing the
                method's own parameters.
            validate: Whether to run built-in constraints (default True).
                Custom hooks run either way, because they may transform the
                value rather than only reject it.
            **updates: Additional field overrides keyed by field name. A field
                named both in *overrides* and here raises `TypeError` rather
                than one silently winning.

        Returns:
            A new, loaded instance of the same class with the overrides applied.

        Raises:
            RuntimeError: If this instance was never loaded.
            TypeError: If *overrides* is not a mapping; if a nested section is
                overridden with a non-mapping (including a whole
                `DotEnvConfig` instance); if a field is named both
                positionally and as a keyword argument; or if *validate* is
                not a `bool`. *validate* is checked before any override is
                merged, validated, or cloned.
            ValueError: If an override key is not a field name (an unknown
                field, a dotted path such as `"db.port"`, or an environment
                variable name), or if a targeted nested section was deleted,
                replaced with a non-section object, or left unloaded.
            TypeCoercionError: If a single overridden value cannot be coerced or
                adopted, or fails a hook that returns `None` for a
                non-optional field, and no other failure is collected.
            ConstraintViolationError: If a single overridden value fails a
                built-in constraint or a validator hook, and no other failure
                is collected.
            MultipleValidationErrors: If several overridden values, optional
                section activations, or changed sections' `post_load()` hooks
                fail. Contains every collected error in traversal order.

        Example:
            ```python
            config = AppConfig.load()

            # One field, by keyword
            debug_config = config.with_overrides(debug=True)

            # A partial nested section plus a raw string through the full pipeline
            test_config = config.with_overrides({"db": {"port": "5433"}})

            assert config.db.port != test_config.db.port
            ```

        See Also:
            - [`reload`][dotenvmodel.config.DotEnvConfig.reload]: Re-read the environment.
            - [`load_from_dict`][dotenvmodel.config.DotEnvConfig.load_from_dict]: Build from scratch.
            - [`cached_override`][dotenvmodel.config.DotEnvConfig.cached_override]: Install a copy for a scoped block.
        """
        if not self._loaded:
            raise RuntimeError(
                f"{type(self).__name__} is not loaded; with_overrides() requires an "
                "instance produced by load(), load_from_dict(), reload(), or a loaded "
                "nested section"
            )
        _require_bool(validate, "validate")
        merged = merge_override_updates(overrides, updates)
        # Structural mistakes are caller errors, not validation failures, so
        # they fail fast here before the copy is cloned or any value is
        # coerced. `validated_overrides()` rejects an unknown key, dotted path,
        # env var name, or non-mapping nested override anywhere in the tree
        # (including a subtree that activates an optional section, which has no
        # loaded target yet); `_validate_override_targets()` then rejects a
        # nested section this instance deleted, replaced, or never loaded.
        validated_overrides(type(self), merged, subject="with_overrides()")
        _validate_override_targets(self, merged)

        clone = _clone_staging_instance(self)
        clones = [clone]
        cloned_bindings: list[tuple[DotEnvConfig, str, DotEnvConfig]] = []
        errors: list[ValidationError] = []
        try:
            _clone_nested_sections(clone, clones, cloned_bindings, config_base=DotEnvConfig)
            # Capture every pre-hook parent->child clone edge while strong
            # references in `clones` / `cloned_bindings` keep every `id` live
            # for the whole call, so no hook can redirect a nested target.
            expected_children: dict[tuple[int, str], DotEnvConfig] = {
                (id(parent), field_name): child for parent, field_name, child in cloned_bindings
            }
            # The copy inherits the source load's `env_dir` so a
            # `resolve_relative_to="env_dir"` override keeps the anchor its
            # loaded siblings have. A dict-loaded source recorded none, which
            # keeps the working-directory fallback.
            recorded_params = self._load_params
            _apply_overrides(
                clone,
                merged,
                validate=validate,
                read_environ=self._read_environ,
                parent_policies=_resolve_parent_policies(clone._parent_section_chain),
                errors=errors,
                expected_children=expected_children,
                is_root=True,
                inherited_sensitive=clone._inherited_sensitive,
                path_base_dir=None if recorded_params is None else recorded_params.env_dir,
            )
            # The single boundary for every collected failure: one error keeps
            # its exact type, several aggregate into `MultipleValidationErrors`,
            # and a masked sensitive diagnostic sheds any ambient caller
            # exception. The copy is discarded either way.
            _raise_collected(errors)
            _clear_detached_section_clones(clone, clones, cloned_bindings)
        except BaseException:
            # Nothing here is visible to the caller yet. Clear the allocated
            # clones themselves: a failing hook may have deleted or replaced the
            # attributes through which a tree walk would otherwise find them.
            for staged in reversed(clones):
                _clear_staging_instance(staged)
            raise
        return cast(Self, clone)

    @classmethod
    def load_from_dict(
        cls,
        data: Mapping[str, str],
        *,
        validate: bool = True,
    ) -> Self:
        """Load configuration from a dictionary (useful for testing).

        When to use:
            - In unit tests for deterministic, isolated config loading
            - When you have config values from a non-env source (e.g., a database)
            - When you want to bypass .env file loading entirely

        When NOT to use:
            - In production: use `load()` to read from environment and .env files

        Note:
            `load_from_dict()` has no `read_dotfiles` / `read_environ`
            knobs: its values come from the mapping, and a string default's
            `${VAR}` template resolves against `os.environ` — the documented
            behavior, kept unchanged. Callers wanting a hermetic template
            load should use `load(read_dotfiles=False, read_environ=False)`
            instead. A field resolved from one of its declared aliases
            records that alias in `field_env_vars`; a value matched only by
            the bare Python field name is not an environment variable, so it
            records `None` there while still counting in `fields_set`.

        Args:
            data: Mapping of environment variable names (or field names) to
                string values. Any `Mapping` with `str` keys and `str` values
                is accepted and is read in place, never copied or mutated.
                Every entry is read up front for the boundary type check (keys
                and values must be `str`), and used entries are read again
                during resolution, so custom mappings should have
                side-effect-free, inexpensive `__getitem__`. Keys can be
                either an env var name
                (e.g., "DATABASE_URL", including any declared fallback alias)
                or the field name (e.g., "database_url") — a field's declared
                aliases are consulted in declaration order before its field
                name. For a config with nested sections, key nested overrides
                by their emitted leaf env var names (e.g., "APP_OIDC_PORT");
                dotted identities such as "oidc.port" (as published in
                describe() output) and a nested section's own env var (e.g.,
                "APP_OIDC" as emitted by recursive=False describe output) are
                not accepted keys and are silently ignored. A bare field name
                ("port") resolves independently in the parent and every nested
                section, so it can set the same field name in more than one
                section
            validate: Whether to perform validation (default True). Set to False
                to skip validation for performance or testing edge cases

        Returns:
            Instance of the config class with all fields populated

        Raises:
            TypeError: If `data` is not a `Mapping`, or a key or value in it
                is not a `str`, or `validate` is not a `bool`. Checked before
                any field is resolved, independent of `validate`
            MissingFieldError: If a required field is missing from the mapping
            TypeCoercionError: If a value cannot be coerced to the field type
            ConstraintViolationError: If a value fails validation constraints
            UnknownFieldError: If `extra_policy="forbid"` finds an unknown key
            MultipleValidationErrors: If multiple validation errors are collected

        Example:
            ```python
            config = Config.load_from_dict({
                "DATABASE_URL": "postgresql://localhost/db",
                "DEBUG": "true",
                "PORT": "8000",
            })

            # Skip validation
            config = Config.load_from_dict(data, validate=False)
            ```

        See Also:
            - [`load`][dotenvmodel.config.DotEnvConfig.load]: For production loading.
        """
        _validate_dict_source(data)
        _require_bool(validate, "validate")
        instance = cls()
        # read_environ=True keeps the documented dict-load behavior: the dict
        # is the field-value source, and template defaults resolve against
        # os.environ (see the Note in this method's docstring). No prefix-scope
        # guard here: a dict load's unknown-key candidates are exactly
        # its own keys, never `os.environ`, so strict policies stay bounded
        # without a prefix. A dict load has no `env_dir` context, so a
        # `resolve_relative_to="env_dir"` field keeps its working-directory
        # fallback.
        _load_fields(
            instance,
            data,
            validate=validate,
            read_environ=True,
            is_root=True,
            path_base_dir=None,
        )
        return instance

    @classmethod
    def load_field(
        cls,
        field_name: str,
        *,
        env: str | None = None,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
        params: LoadParams | None = None,
        dotenv_layer: DotenvLayer | None = None,
        environ: Mapping[str, str] | None = None,
        validate: bool = True,
        require_explicit: bool = False,
    ) -> Any:
        """Resolve one typed, validated leaf field without loading the config.

        Bootstrap scripts, CLI subcommands, health checks, and pre-startup
        hooks often need a single value — `AppConfig.load_field("db.port")` —
        and must not be blocked by an unrelated required field, by an
        `extra_policy` scan over the whole namespace, or by a `post_load()`
        cross-field hook. The field still resolves through the pipeline
        `load()` uses: the same knobs (`env`, `override`, `env_dir`,
        `read_dotfiles`, `read_environ`, `load_local`, and the class's
        `env_selector_var`), the same inherited section policies, and the same
        coercion, constraint, validator, and sensitive-value handling. One
        combination is fully hermetic instead: `read_dotfiles=False` with an
        *environ* mapping and no *params* record consults no load-control knob
        from the process environment at all (see the *environ* argument).

        `field_name` is a **Python field path**, never an environment
        variable name: a top-level leaf is its own name (`"port"`) and a
        nested leaf is its exact dotted path from this class (`"db.port"`,
        `"a.b.c"`). Only leaves resolve — a nested section container
        (`"db"`) is not a value, so ask for one of its fields instead. The
        path is checked against the schema before any dotfile is read, so a
        typo raises `ValueError` even when `env_dir` is missing.

        Only the named field is processed. Unrelated fields are never resolved
        or validated, so a missing required sibling does not matter;
        `extra_policy` never runs, because that policy governs a whole load's
        namespace; and no `post_load()` hook runs on this class or on any
        nested section, because the value is returned on its own rather than
        as part of a loaded instance.

        Because resolution is strictly leaf-only, optional-section activation
        (`Optional[NestedConfig]`) is NOT evaluated: resolving a leaf inside an
        optional nested section resolves that leaf as if its enclosing section
        were active — returning its default or raising `MissingFieldError`,
        even when full `load()` would leave the section `None`.

        `validate` controls the built-in constraints (`ge`/`le`, `choices`,
        `min_length`, and so on) exactly as it does in `load()`: with
        `validate=False` they are skipped, while coercion, the section's strip
        and URL-unquoting policies, and the custom hooks (`Field(validator=...)`
        and `@field_validator`, in both `mode="before"` and `"after"`) still
        run. A hook on a nested section binds to an instance of that section
        class, exactly as it does when the section loads — but that instance is
        bare, because no sibling field was loaded, so a sibling attribute is
        `None` and a hook must judge the value it is handed rather than other
        fields.

        Validate at the boundary before the schema walk or any I/O: a
        non-`LoadParams` *params*, non-`DotenvLayer` *dotenv_layer*, or
        non-`Mapping` *environ* raises a `TypeError` naming only the value's
        type, and an explicit `read_dotfiles=False` together with a
        *dotenv_layer* (or an explicit `read_environ=False` together with an
        *environ* mapping) raises `ValueError`: each pair contradicts itself,
        because nothing would be read from the supplied argument.

        With `require_explicit=True` the lookup refuses to fall back to the
        field's own default: an unset variable, or a blank value that would
        resolve the default for a non-`Optional` field, raises
        `MissingFieldError` before `default_factory`, a `${VAR}` default
        template, or default validation runs. Any external value still
        resolves — including a blank `""` that is the configured value for an
        `Optional[T]`, a `str`, a collection, or a declared blank
        `Literal`/`Enum` member — and the rule stays active with
        `validate=False`. Use `load_field_with_source()` when the provenance is
        part of the answer: it returns the same value together with the
        `FieldSource` that supplied it.

        Diagnostics carry the same sensitive-value protection as `load()`: a
        `SecretStr`, DSN, or `Field(sensitive=True)` field masks its value in
        coercion, constraint, and validator errors, and the exception chain is
        detached so an enclosing `except` block cannot reintroduce it.

        When to use:
            - To read one setting before the rest of the config can load
              (a port for a health check, a log level for early setup)
            - To validate a single field in a script or CLI subcommand

        When NOT to use:
            - When the whole config is needed: `load()` costs one cascade read
              and returns every field
            - When cross-field `post_load()` invariants matter: they are
              deliberately not run here
            - When optional-section activation (`Optional[NestedConfig]`)
              matters: `load_field()` resolves the leaf directly without
              evaluating whether its enclosing section is active

        Args:
            field_name: The leaf's Python field path — a top-level field name,
                or the exact dotted path to a nested section's field.
            env: Environment name (e.g., "dev", "prod", "test"). Outside the
                hermetic combination described under *environ*, if None, reads
                the class's `env_selector_var` (when set) and then the `ENV`
                environment variable, defaulting to "dev".
            override: If True, .env file values take precedence over existing
                environment variables. Outside the hermetic combination
                described under *environ*, if None, `DOTENV_OVERRIDE` applies,
                else False.
            env_dir: Custom base directory for .env files — a `str` is
                accepted and converted to a `Path`. Outside the hermetic
                combination described under *environ*, if None, uses the
                `DOTENV_DIR` environment variable or current working directory.
            read_dotfiles: If False, skip the .env cascade entirely — no files
                are probed and a missing `env_dir` does not raise. Paired with
                an *environ* mapping and no *params* record, the whole lookup
                is hermetic: no load-control knob is read from the process
                environment.
            read_environ: If False, `os.environ` is excluded as a value source,
                leaving the merged dotfile cascade and field defaults.
            load_local: Whether `.env.local` and `.env.{env}.local` are read.
                Outside the hermetic combination described under *environ*, if
                None, `DOTENV_LOAD_LOCAL` applies, else the default: skip
                `.local` files only when the resolved env is "test".
            params: A resolved `LoadParams` record — either
                `config.loaded_with()` or
                `resolve_load_params(..., env_selector_var=cls.env_selector_var)`
                — supplying ``env``, ``override``, ``env_dir``,
                ``read_dotfiles``, ``read_environ``, and ``load_local`` for
                every keyword left as `None`. Pass `cls.env_selector_var` when
                calling `resolve_load_params()` without an explicit `env` so
                class-scoped environment selectors match `load()`. Each
                explicit keyword still wins over the record, which wins over
                the ambient `ENV` / `DOTENV_*` tier. A fully resolved record
                leaves no knob to the ambient tier, so a lookup driven by one
                reads no ambient control knob. Recorded `load()`
                overrides are never replayed.
            dotenv_layer: An already-read `DotenvLayer` snapshot — produced by
                passing that same *params* record into
                `read_env_files(params=params)` — to resolve the field from.
                Supplying it skips the cascade read entirely: no filesystem
                probe, no duplicate-key warning, and no re-interpolation, so
                one snapshot can serve any number of fields. The layer is
                consumed verbatim: later explicit lookup knobs (such as
                `read_environ=False` or `load_local=False`) affect only
                per-field process-environment lookup and string-default
                interpolation — they never re-read the cascade, drop `.local`
                keys already merged into the layer, or rewrite/undo `${VAR}`
                interpolation already applied when the layer was read. A
                supplied layer wins over a recorded or ambient
                `read_dotfiles=False`, because the snapshot is already in hand;
                only an explicit `read_dotfiles=False` conflicts with it.
            environ: A `Mapping[str, str]` to read instead of `os.environ` for
                this lookup: the field's own value, the `${VAR}` base for
                dotfile values, and the `${VAR}` base for a string default.
                Nothing is read from the process environment as a value
                source, so a test, a CLI, or a multi-tenant caller can resolve
                one field hermetically, including with a read-only mapping
                such as `types.MappingProxyType`, without mutating
                `os.environ`. The mapping is a value source in its own right:
                it wins over a `params=LoadParams(read_environ=False, ...)`
                record and over `DOTENV_READ_ENVIRON`, while an explicit
                `read_environ=False` alongside it raises `ValueError` because
                nothing would be read from it. An empty mapping is still
                explicit: no value falls back to `os.environ`. Field lookup
                and interpolation stay exact-case on every platform. The
                load-control knobs (`ENV`, the class's `env_selector_var`,
                `DOTENV_DIR`, `DOTENV_OVERRIDE`, `DOTENV_READ_DOTFILES`,
                `DOTENV_LOAD_LOCAL`) still resolve through
                `resolve_load_params()` from the process environment — except
                when the mapping is paired with an explicit
                `read_dotfiles=False` and no *params* record: that lookup is
                fully hermetic, consulting no control knob, with unset
                arguments taking their documented defaults (`env="dev"`,
                `env_dir` the current working directory, `override=False`,
                `read_environ=True`, `load_local` off in the `"test"`
                environment). Outside that shape, pass explicit knobs or a
                resolved *params* record for a fully hermetic lookup. A
                supplied *dotenv_layer* is never re-interpolated, so with a
                snapshot the mapping only supplies the field lookup and
                string-default interpolation.
            validate: Whether to enforce the field's built-in constraints
                (default True). Custom hooks run either way, because they may
                transform the value rather than only reject it.
            require_explicit: If True, guarantee that the returned value does
                not come from the field's own default, raising
                `MissingFieldError` for an unset variable or for a blank value
                that would fall back for a non-`Optional` field. The check runs
                before `default_factory`, a `${VAR}` default template, and
                default validation, and stays active with `validate=False`. A
                blank `""` that is itself the configured value for an
                `Optional[T]` field (`None` with external provenance), `str`,
                collection, or declared blank `Literal`/`Enum` member still
                passes. For an active leaf without overrides this matches
                `load()`'s `fields_set`, with two deliberate exceptions:
                (1) single-field lookups are leaf-only and do not evaluate
                optional-section activation (`Optional[NestedConfig]`), so a
                leaf inside an inactive or required optional section can pass
                with external provenance (for example `""` on a `str` leaf,
                which never activates a section) even when full `load()` leaves
                the section `None` or raises `MissingFieldError`; and
                (2) recorded `load(overrides=...)` entries count in the loaded
                instance's `fields_set` but are never replayed by
                `params=config.loaded_with()`.

        Returns:
            The coerced, validated value, as `load()` resolves it for that leaf
            when its enclosing section is active — before any `post_load()`
            hook on the class or a section rewrites it.

        Raises:
            TypeError: If *params* is not a `LoadParams` instance or None,
                *dotenv_layer* is not a `DotenvLayer` or None, *environ* is not
                a `Mapping` (or carries a non-`str` key or value), *validate*
                or *require_explicit* is not a `bool`, or *override*,
                *read_dotfiles*, *read_environ*, or *load_local* is neither a
                `bool` nor `None`. The message names only the offending type,
                never the value, so a mistyped record, layer, mapping, or flag
                cannot leak a secret into a diagnostic. All checks run before
                the schema walk or any file I/O.
            ValueError: If `field_name` is not a leaf field path of this schema
                (an unknown name, an environment variable name, or a nested
                section container), if `env` contains invalid characters, if
                the config tree contains a cyclic nested section, if an
                explicit `read_dotfiles=False` is combined with a
                *dotenv_layer*, or if an explicit `read_environ=False` is
                combined with *environ*. The path and argument checks run
                before any dotfile is read.
            MissingFieldError: If the field is required and no source supplies
                it, or if `require_explicit=True` and the only available value
                is the field's own default.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded — the schema cannot be walked, so
                no field path can be resolved at all.
            TypeCoercionError: If the resolved value cannot be coerced to the
                field type, or a hook returns `None` for a non-optional field.
            ConstraintViolationError: If the value fails a built-in constraint
                or a validator hook (only reachable when `validate=True` for
                built-in constraints).
            FileNotFoundError: If dotfiles are read and the resolved `env_dir`
                does not exist.
            NotADirectoryError: If dotfiles are read and the resolved `env_dir`
                exists but is not a directory.

        Example:
            ```python
            class Database(DotEnvConfig):
                env_prefix = "APP_DB_"
                host: str = Field(default="localhost")
                port: int = Field(default=5432, ge=1, le=65535)


            class AppConfig(DotEnvConfig):
                env_prefix = "APP_"
                log_level: str = Field(default="INFO")
                db: Database = Field(default_factory=Database)


            # None of these calls depends on any other field in the schema.
            level = AppConfig.load_field("log_level")
            port = AppConfig.load_field("db.port")

            # Hermetic: this mapping is the whole environment for the lookup.
            port = AppConfig.load_field(
                "db.port", read_dotfiles=False, environ={"APP_DB_PORT": "6543"}
            )

            # One cascade snapshot, reused across every field.
            # Pass `env_selector_var=AppConfig.env_selector_var` when omitting `env`.
            from dotenvmodel import read_env_files, resolve_load_params

            params = resolve_load_params(env="prod", env_selector_var=AppConfig.env_selector_var)
            layer = read_env_files(params=params)
            level = AppConfig.load_field("log_level", params=params, dotenv_layer=layer)
            port = AppConfig.load_field("db.port", params=params, dotenv_layer=layer)
            ```

        See Also:
            - [`load`][dotenvmodel.config.DotEnvConfig.load]: Load every field.
            - [`load_field_with_source`][dotenvmodel.config.DotEnvConfig.load_field_with_source]:
              The same lookup, also returning the `FieldSource` that supplied the value.
            - [`iter_fields`][dotenvmodel.config.DotEnvConfig.iter_fields]:
              Enumerate the leaf paths this method accepts.
            - [`read_env_files`][dotenvmodel.loading.read_env_files]: Read the
              cascade snapshot a `dotenv_layer` argument carries.
        """
        # The engine also reports provenance; this entry point returns the value alone.
        value, _source = cls._load_field(
            field_name,
            env=env,
            override=override,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
            params=params,
            dotenv_layer=dotenv_layer,
            environ=environ,
            validate=validate,
            require_explicit=require_explicit,
            method_name="load_field",
        )
        return value

    @classmethod
    def load_field_with_source(
        cls,
        field_name: str,
        *,
        env: str | None = None,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
        params: LoadParams | None = None,
        dotenv_layer: DotenvLayer | None = None,
        environ: Mapping[str, str] | None = None,
        validate: bool = True,
        require_explicit: bool = False,
    ) -> tuple[Any, FieldSource]:
        """Resolve one leaf like `load_field()`, also reporting where it came from.

        Shares the exact lookup, validation, snapshot-pairing (`params` +
        `dotenv_layer`), and `require_explicit` contract of `load_field()`; see
        that method for full details (including the verbatim-layer rule and the
        two deliberate `fields_set` exceptions for leaf-only optional sections
        and non-replayed `load(overrides=...)`).

        The sole behavioral differences are the return value — `(value, source)`
        where `source` is `"environ"`, `"dotenv"`, or `"default"` (matching
        `load()`'s `field_sources` for an active leaf without overrides) — and
        that path errors name `load_field_with_source()`.

        Args:
            field_name: The leaf's Python field path. Path errors name this
                method.
            env: Same as `load_field()`.
            override: Same as `load_field()`.
            env_dir: Same as `load_field()`.
            read_dotfiles: Same as `load_field()`.
            read_environ: Same as `load_field()`.
            load_local: Same as `load_field()`.
            params: Same as `load_field()` — reuse `config.loaded_with()` or
                `resolve_load_params(..., env_selector_var=cls.env_selector_var)`.
            dotenv_layer: Same as `load_field()` — pair with `params` via
                `read_env_files(params=params)`; consumed verbatim.
            environ: Same as `load_field()`: a value from the mapping reports
                `"environ"`, exactly as a process-environment value does.
            validate: Same as `load_field()`.
            require_explicit: Same as `load_field()` — guarantee the value does
                not come from the field's own default (`source != "default"`).

        Returns:
            The coerced, validated value and the `FieldSource` that supplied
            it: `"environ"`, `"dotenv"`, or `"default"`.

        Raises:
            TypeError: If *params*, *dotenv_layer*, *environ*, *validate*,
                *require_explicit*, or any boolean load knob has the wrong
                type; the message names only the offending type. All checks
                run before the schema walk or any file I/O.
            ValueError: If `field_name` is not a leaf field path, `env`
                contains invalid characters, the config tree contains a cyclic
                nested section, an explicit `read_dotfiles=False` is combined
                with *dotenv_layer*, or an explicit `read_environ=False` is
                combined with *environ*.
            MissingFieldError: If the field is required and unset, or if
                `require_explicit=True` and only the field's own default is
                available.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.
            TypeCoercionError: If the resolved value cannot be coerced to the
                field type, or a hook returns `None` for a non-optional field.
            ConstraintViolationError: If the value fails a built-in constraint
                or a validator hook.
            FileNotFoundError: If dotfiles are read and the resolved `env_dir`
                does not exist.
            NotADirectoryError: If dotfiles are read and the resolved `env_dir`
                exists but is not a directory.

        Example:
            ```python
            value, source = AppConfig.load_field_with_source("db.port")
            if source == "default":
                print("APP_DB_PORT was not configured; using", value)

            # Fail fast instead of falling back to a default.
            port, _ = AppConfig.load_field_with_source("db.port", require_explicit=True)

            # Provenance from a hermetic mapping: source is "environ".
            port, source = AppConfig.load_field_with_source(
                "db.port", read_dotfiles=False, environ={"APP_DB_PORT": "6543"}
            )
            ```

        See Also:
            - [`load_field`][dotenvmodel.config.DotEnvConfig.load_field]: Full
              contract and value-only counterpart.
            - [`field_sources`][dotenvmodel.config.DotEnvConfig.field_sources]:
              Whole-config provenance map for active sections.
        """
        return cls._load_field(
            field_name,
            env=env,
            override=override,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
            params=params,
            dotenv_layer=dotenv_layer,
            environ=environ,
            validate=validate,
            require_explicit=require_explicit,
            method_name="load_field_with_source",
        )

    @classmethod
    def _load_field(
        cls,
        field_name: str,
        *,
        env: str | None = None,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
        params: LoadParams | None = None,
        dotenv_layer: DotenvLayer | None = None,
        environ: Mapping[str, str] | None = None,
        validate: bool = True,
        require_explicit: bool = False,
        method_name: str = "load_field",
    ) -> tuple[Any, FieldSource]:
        """Forward to the single-field engine with this module's live layer reader.

        Kept on the config class as the one narrow adapter between this facade
        and `dotenvmodel._single_field`: the free engine takes its layer reader
        explicitly, so passing `_layer_for` here keeps
        `dotenvmodel.config.read_env_files` the single patch point for dotfile
        reads while the engine itself never imports this module at runtime. The
        full contract lives in `_single_field._load_field()`.
        """
        return _single_field_load_field(
            cls,
            field_name,
            read_layer=_layer_for,
            env=env,
            override=override,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=load_local,
            params=params,
            dotenv_layer=dotenv_layer,
            environ=environ,
            validate=validate,
            require_explicit=require_explicit,
            method_name=method_name,
        )

    @classmethod
    def cached(
        cls,
        env: str | None = None,
        *,
        override: bool | None = None,
        env_dir: Path | str | None = None,
        read_dotfiles: bool | None = None,
        read_environ: bool | None = None,
        load_local: bool | None = None,
    ) -> Self:
        """Return this class's cached instance, loading when cold or expired.

        Lazy and thread-safe: concurrent callers of a cold or expired cache race
        on a lock; only one calls `load()`, the rest block and receive the same
        instance. While that entry is live, calls from any thread return it
        immediately without re-reading the environment and ignore their arguments
        (a warning is logged if the caller's arguments resolve differently from
        the `LoadParams` the cached instance holds).

        The cached instance is stored as a private class attribute on the config
        class itself (not in a module-level registry), so its lifetime is tied
        to the class object — when nothing else references the class, both the
        class and its cached instance become collectible together.

        By default the cached instance never expires. Set the class-level
        `cached_ttl` to a `timedelta` or a positive number of seconds to bound
        its lifetime: once that much monotonic time has passed since the load
        finished, the next call refreshes the cache (the old instance is
        dropped and `load()` runs again). `is_cached()` and `peek_cached()`
        report `False` / `None` for an expired entry without triggering that
        load.

        Calling `.reload()` on the returned instance mutates it in place; since
        `cached()` returns that same object, subsequent `cached()` calls see the
        reloaded values — for as long as the entry has not expired.

        This is the supported way to get a single shared instance in application
        code. Call `reset_cached()` to force the next `cached()` call to reload —
        this is the supported way to exercise more than one configuration in the
        same process (e.g. between tests).

        When to use:
            - In application code to obtain a single shared config instance
            - When you want lazy initialization that reads the environment only
              when a cache is cold or expired
            - When you need thread-safe singleton initialization without
              hand-rolling your own lock

        When NOT to use:
            - In tests that need different configurations per test: use
              `cached_override()` for a scoped, self-restoring override, or call
              `reset_cached()` in a fixture between tests; otherwise use
              `load()` or `load_from_dict()` instead of `cached()`
            - When you need multiple instances with different parameters
            - From within a `post_load()` hook or field `validator` on the same
              class: a reentrant `cached()` call for the same class while its
              load or expired refresh is still in flight raises `RuntimeError`
              (see below).
              Calling `cached()` for *other* classes from those hooks is
              supported.

        Args:
            env: Environment name (e.g., "dev", "prod", "test"). If None, reads
                the class's `env_selector_var` (when set) and then the `ENV`
                environment variable, defaulting to "dev". Used when populating
                a cold or expired cache; ignored while a live instance is cached.
            override: If True, .env file values take precedence over existing
                environment variables. If False or None (the default),
                existing environment variables take precedence over .env
                files. Used when populating a cold or expired cache; ignored
                while a live instance is cached.
            env_dir: Custom base directory for .env files — a `str` is
                accepted and converted to a `Path`. If None, uses
                the `DOTENV_DIR` environment variable or current working directory.
                Used when populating a cold or expired cache; ignored while a
                live instance is cached.
            read_dotfiles: If False, skip the .env cascade entirely (see
                `load()`). Used when populating a cold or expired cache;
                ignored while a live instance is cached.
            read_environ: If False, exclude `os.environ` as a value source
                (see `load()`). Used when populating a cold or expired cache;
                ignored while a live instance is cached.
            load_local: Whether to include `.local` files (see `load()`).
                Used when populating a cold or expired cache; ignored while a
                live instance is cached.

        Returns:
            The cached instance of this config class. A cold or expired cache
            loads and caches a new instance; a live cache returns its existing
            instance.

        Raises:
            MissingFieldError: If a required field is not set in any source
                (when populating a cold or expired cache)
            TypeCoercionError: If a value cannot be coerced to the field type
                (when populating a cold or expired cache)
            ConstraintViolationError: If a value fails validation constraints
                (when populating a cold or expired cache)
            UnknownFieldError: If `extra_policy="forbid"` finds an unknown key
                (when populating a cold or expired cache)
            MultipleValidationErrors: If multiple validation errors are collected
                (when populating a cold or expired cache)
            ValueError: If the resolved `env` contains invalid characters (path
                traversal protection), if `extra_policy` is `warn`/`forbid`,
                the default `extra_policy_scope="all"` scans the process
                environment, and no prefix scope covers every leaf (see `load()`),
                or if `cached_ttl` is not finite or not positive (when populating
                a cold or expired cache)
            RuntimeError: If `cached()` is called reentrantly for the same
                class from within that class's own `load()` / `post_load()` /
                field `validator` hooks. The internal lock is reentrant, so
                the nested call would not deadlock — it would see a cold or expired
                cache and recurse into `load()` without bound; it is rejected
                instead. A circular cross-class hook chain (A's hook loads B,
                B's hook loads A) collapses back onto the first class and
                raises the same `RuntimeError`. Calling `cached()` for other
                classes from hooks is supported. Hooks that need the instance
                mid-load should use `self`, or call `cls.load()` directly with
                re-entry guarding (an unconditional `cls.load()` inside
                `post_load()` re-runs the hooks and recurses until
                `RecursionError`). This guard also covers a reentrant call made
                while an expired entry is being refreshed.
            TypeError: If the class's [`cached_ttl`][dotenvmodel.config.DotEnvConfig.cached_ttl]
                is neither `None`, a `timedelta`, nor a number of seconds, or if
                `override`, `read_dotfiles`, `read_environ`, or `load_local` is
                neither a `bool` nor `None`. Boolean options are checked on every
                path, including a warm cache or `cached_override()` block.

        Example:
            ```python
            # Application code — a cold cache loads, live entries are reused
            config = AppConfig.cached()
            config.port  # 8000

            # In tests, reset between configurations
            AppConfig.reset_cached()
            os.environ["PORT"] = "9000"
            config = AppConfig.cached()
            config.port  # 9000

            # reload() on the cached instance is visible to all holders
            config.reload(env="prod")
            AppConfig.cached().port  # prod value
            ```

        See Also:
            - [`load`][dotenvmodel.config.DotEnvConfig.load]: One-shot loading.
            - [`is_cached`][dotenvmodel.config.DotEnvConfig.is_cached]: Check
              the cache without loading it.
            - [`peek_cached`][dotenvmodel.config.DotEnvConfig.peek_cached]:
              Read the cached instance without loading it.
            - [`reset_cached`][dotenvmodel.config.DotEnvConfig.reset_cached]:
              Clear the cache for this class.
            - [`cached_override`][dotenvmodel.config.DotEnvConfig.cached_override]:
              Scoped, self-restoring override for tests.
        """
        return cast(
            Self,
            acquire_cached(cls, env, override, env_dir, read_dotfiles, read_environ, load_local),
        )

    @classmethod
    def is_cached(cls) -> bool:
        """Return whether this exact class has a cached `cached()` instance.

        A read-only probe: it inspects this class's own cache entry, performs
        no environment or file I/O, and never calls `load()`. Safe to call
        before startup to decide whether a config has already been loaded.
        Only the exact class is inspected — a subclass of a cached class
        reports `False` until it has been cached itself. Also returns `True`
        while a `cached_override()` block is active (the override instance is
        the cached instance for the block's duration), and `False` once the
        entry's `cached_ttl` deadline has passed even though the expired record
        is still in place (the next `cached()` call refreshes it). Both this
        probe and `peek_cached()` are deliberately lock-free, transient
        point-in-time observations — not for check-then-act synchronization.

        When to use:
            - Pre-startup checks that need to fail closed before a config is
              loaded (e.g. an allow-list check that must not trigger I/O)
            - Tests that assert on cache state without loading

        Returns:
            `True` if this class has its own cached instance, `False` otherwise.

        Example:
            ```python
            assert AppConfig.is_cached() is False
            config = AppConfig.cached()
            assert AppConfig.is_cached() is True
            ```

        See Also:
            - [`peek_cached`][dotenvmodel.config.DotEnvConfig.peek_cached]: Get
              the instance without loading it.
            - [`reset_cached`][dotenvmodel.config.DotEnvConfig.reset_cached]:
              Clear the cache for this class.
        """
        return has_cached(cls)

    @classmethod
    def peek_cached(cls) -> Self | None:
        """Return this class's cached instance without loading one.

        A read-only probe: it reads the instance `cached()` already stored,
        performs no environment or file I/O, and never calls `load()`. Returns
        `None` when this exact class has not been cached. While a
        `cached_override()` block is active, the override instance is
        returned. An entry whose `cached_ttl` deadline has passed reads as
        `None` (without being discarded: the next `cached()` call refreshes
        it). A subclass of a cached class gets `None` until it has been
        cached itself. Like `is_cached()`, this is a deliberately lock-free,
        transient point-in-time observation — not for check-then-act
        synchronization.

        When to use:
            - Reading an already-loaded config in pre-startup checks that must
              not trigger `load()` (e.g. an SSRF allow-list that fails closed)
            - Asserting on cache state in tests without loading

        Returns:
            The cached instance, or `None` if this class is not cached.

        Example:
            ```python
            cached = AppConfig.peek_cached()
            if cached is None:
                raise RuntimeError("AppConfig must be loaded before URL validation")
            check_url(cached.base_url)
            ```

        See Also:
            - [`is_cached`][dotenvmodel.config.DotEnvConfig.is_cached]: Boolean
              form of the same probe.
            - [`cached`][dotenvmodel.config.DotEnvConfig.cached]: Loads on a
              cold or expired cache.
        """
        return cast(Self | None, get_cached(cls))

    @classmethod
    def reset_cached(cls) -> None:
        """Clear this class's cached `cached()` instance, if any.

        The next call to `cached()` will call `load()` again. Use this in test
        teardown/fixtures when a test changes environment variables and needs
        `cached()` to observe the new values. For a single test that needs a
        different config, prefer `cached_override()` (scoped and self-restoring).
        Only affects this exact class — other `DotEnvConfig` subclasses' caches
        are unaffected.

        When to use:
            - In test fixtures to ensure each test gets a fresh config
            - After changing environment variables to force `cached()` to
              re-read the environment

        Raises:
            RuntimeError: If called for this class from within that same
                class's own in-flight `load()` / `post_load()` / field
                `validator` hook: the load installs its instance when it
                completes, which would silently undo the reset. Calling
                `reset_cached()` for *other* classes from hooks is fine.

        Example:
            ```python
            @pytest.fixture(autouse=True)
            def reset_config_cache():
                yield
                AppConfig.reset_cached()
            ```

        See Also:
            - [`cached`][dotenvmodel.config.DotEnvConfig.cached]: Get the
              cached instance.
        """
        clear_cached(cls)

    @classmethod
    @contextmanager
    def cached_override(cls, instance: Self) -> Generator[Self, None, None]:
        """Temporarily replace the cached() instance for this class inside a `with` block.

        On exit, restores whatever was cached before the `with` block started —
        the previous instance if one existed, or nothing (uncached) if `cached()`
        had never been called. Restoration happens even if the `with` block
        raises. This is a scoped, self-cleaning alternative to `reset_cached()`
        for tests: a forgotten `reset_cached()` call leaks state into the next
        test, whereas `cached_override()` cannot forget to clean up.

        Warning:
            ``cached_override()`` is not designed for use while other threads
            may concurrently call ``cached()`` on the same class. The override
            window (between the initial set and the final restore) is not
            synchronized against concurrent readers beyond the lock-protected
            set/restore operations themselves. Overlapping a
            ``cached_override()`` block with genuinely concurrent cross-thread
            ``cached()`` calls on the same class is unsupported and racy in
            terms of *which* threads observe the override vs. the restored
            value during the transition, even though no data corruption occurs.

        Args:
            instance: The instance `cached()` should return for the duration of
                the `with` block.

        Yields:
            `instance`, unchanged, for convenience in a `with ... as` binding.

        Raises:
            RuntimeError: If entered for this class from within that same
                class's own in-flight `load()` / `post_load()` / field
                `validator` hook: the load installs its instance when it
                completes, which would silently discard the override. Calling
                `cached_override()` for *other* classes from hooks is fine.

        Example:
            ```python
            test_config = AppConfig.load_from_dict({"PORT": "9000"})
            with AppConfig.cached_override(test_config):
                assert AppConfig.cached() is test_config
            # Previous cached() state (or absence of one) is restored here.
            ```

        See Also:
            - [`reset_cached`][dotenvmodel.config.DotEnvConfig.reset_cached]:
              Unconditional clear, not scoped/auto-restoring.
        """
        had_cached, previous = begin_override(cls, instance)
        try:
            yield instance
        finally:
            end_override(cls, had_cached, previous)

    def post_load(self) -> list[ValidationError] | None:
        """Normalize derived values and run cross-field validation after loading.

        Runs once after all fields are loaded and validated on `load()`,
        `load_from_dict()`, `reload()`, and nested config loading.
        `with_overrides()` runs it on changed nested sections and then on the
        root copy, skipping any branch (and its ancestors) whose overrides
        failed. Always runs, including with `validate=False` (consistent
        with the per-field `validator` hook: transformation is part of
        loading). The default implementation is a no-op.

        Usage modes (combinable in one body):

        - Fix / transform: mutate `self` (e.g. apply fallback values),
          return `None`.
        - Cross-validate: return a list of `ValidationError`. One error is
          raised directly; several are raised as `MultipleValidationErrors`.
        - Continue: log or swallow issues internally, return `None`.
        - Fatal: raise; an exception that is neither `ValidationError`
          nor `MultipleValidationErrors` propagates unchanged.

        Tag each returned error with the primary field name and reference
        other participating fields in `error_msg`. Do not embed secret
        values in `error_msg` — the library redacts the `value` attribute
        but cannot mask prose. The same applies to exceptions raised from
        the hook: they propagate unmasked, so never interpolate secrets
        into a raised exception's message. The hook runs only when every
        field loaded cleanly, and does not run on bare `Cls()` construction.

        Load state is committed before the hook runs, so `self.loaded_with()`
        returns the parameters of the load in progress. That covers a root
        config and every nested section, on `load()` and on the new record
        during `reload()`. Use it to branch on the selected environment or
        file settings without re-deriving them. It raises `RuntimeError` for an
        instance built by `load_from_dict()`, which has no environment load to
        report.

        On a successful `reload()`, its mutations are committed to the
        caller's instance together with the reloaded fields; when it returns
        errors or raises, the reload is discarded and the caller's instance
        keeps the state it held before the call. During `reload()`, both
        `post_load()` and instance-bound `@field_validator` methods execute
        against a temporary shallow staging clone whose attributes are cleared
        once `reload()` completes: hooks must not retain or publish `self` or
        bound methods of `self` in external registries, caches, or callbacks
        (register the instance after `load()`/`reload()` returns instead), and
        mutating a *shared* object in place — a custom attribute, a slot
        value, or a `default_factory` returning a shared object — is not
        rolled back on failure.

        Returns:
            `None` or an empty list on success; a list of `ValidationError`
            describing cross-field violations otherwise.

        Example:
            ```python
            class DatabaseConfig(DotEnvConfig):
                primary_dsn: str = Field()
                replica_dsn: str | None = Field(default=None)
                pool_min: int = Field(default=1)
                pool_max: int = Field(default=10)

                def post_load(self) -> list[ValidationError] | None:
                    # Fix / transform: fall back to the primary DSN.
                    if self.replica_dsn is None:
                        self.replica_dsn = self.primary_dsn

                    # Cross-validate: pool bounds must stay coherent.
                    if self.pool_min > self.pool_max:
                        return [
                            ValidationError(
                                field_name="pool_min",
                                value=self.pool_min,
                                error_msg="pool_min must be <= pool_max",
                            )
                        ]
                    return None
            ```

        See Also:
            - [`load`][dotenvmodel.config.DotEnvConfig.load]: Triggers this hook.
            - [`reload`][dotenvmodel.config.DotEnvConfig.reload]: Re-runs this hook.
            - [`Field`][dotenvmodel.fields.Field]: Per-field `validator` hook for
              single-field validation and transformation.
            - [`MultipleValidationErrors`][dotenvmodel.exceptions.MultipleValidationErrors]:
              Raised when this hook returns several errors.
        """
        return None

    def dict(self) -> dict[str, Any]:
        """Return configuration as a dictionary with actual values.

        Returns:
            Dictionary mapping field names to their current values

        Example:
            ```python
            config = Config.load()
            print(config.dict())
            # {'database_url': 'postgresql://...', 'debug': True, 'port': 8000}
            ```

        See Also:
            - [`get`][dotenvmodel.config.DotEnvConfig.get]: Get a single value with default.
        """
        result = {}
        for field_name in self._fields:
            if hasattr(self, field_name):
                result[field_name] = getattr(self, field_name)
        return result

    def get(self, key: str, default: Any = None) -> Any:
        """Get a configuration value by key with optional default.

        Args:
            key: Field name to look up
            default: Default value if field not found (default None)

        Returns:
            Field value if the field exists and is set, otherwise the default value

        Example:
            ```python
            timeout = config.get('timeout', 30)  # Returns 30 if timeout not set
            ```

        See Also:
            - [`dict`][dotenvmodel.config.DotEnvConfig.dict]: Get all values as dict.
        """
        return getattr(self, key, default)

    def __repr__(self) -> str:
        field_strs = []
        for field_name, (field_type, field_info) in self._fields.items():
            if hasattr(self, field_name):
                value = getattr(self, field_name)
                # A sensitive value that masks itself (SecretStr/BaseDsn) keeps
                # its own precise repr. A value that would render verbatim is
                # replaced by the plain mask string, never a SecretStr, so the
                # repr does not lie about the field's runtime type. An instance
                # extracted from a sensitive mount masks every field for the
                # same reason.
                if (
                    value is not None
                    and (self._inherited_sensitive or _is_sensitive_field(field_info, field_type))
                    and not is_sensitive_value(value)
                ):
                    field_strs.append(f"{field_name}='{SENSITIVE_MASK}'")
                else:
                    field_strs.append(f"{field_name}={value!r}")
        return f"{self.__class__.__name__}({', '.join(field_strs)})"

    @classmethod
    def get_fields(cls) -> builtins.dict[str, tuple[Any, FieldInfo]]:
        """Get all fields defined on this configuration class.

        Returns a fresh dictionary holding an isolated snapshot of each field's
        `FieldInfo`. Built-in containers (the literal default, `choices`,
        nested containers inside metadata values, and validator lists) are
        copied, so mutating a copied container or snapshot attribute cannot
        change the class's declared schema, loading, redaction, `describe()`
        output, or generated `.env.example`. Immutable scalars, validator
        callables/hooks, and opaque metadata values or choice entries (locks,
        modules, custom objects) are shared references and must be treated as
        read-only; mutating a shared opaque object can still affect matching,
        rendering, or loading where it is read. An uncopyable literal default
        raises `TypeError` here, matching the documented default contract. The
        returned snapshot keeps declared state: inherited
        `url_unquote`, `interpolate`, and `finite` options stay unresolved, and
        `sensitive` reflects only the field's own declaration. Runtime
        configuration belongs in `Field(...)` declarations, not in mutation of an
        inspection result.

        This is an inspection helper only: `describe()`, `generate_env_example()`,
        `load()`, `load_from_dict()`, and `reload()` read the metaclass-assembled
        `_fields` registry directly, so overriding `get_fields()` affects its own
        callers only and does not alter schema rendering or loading.

        Returns:
            Dictionary mapping field names to tuples of (field type, FieldInfo).

        Example:
            ```python
            fields = AppConfig.get_fields()
            for name, (field_type, field_info) in fields.items():
                print(f"{name}: {field_type}, required={field_info.required}")
            ```

        See Also:
            - [`FieldInfo`][dotenvmodel.fields.FieldInfo]: Field metadata class.
        """
        return {
            field_name: (field_type, field_info._isolated_copy())
            for field_name, (field_type, field_info) in cls._fields.items()
        }

    @classmethod
    def iter_fields(cls, *, recursive: bool = True) -> Iterator[FieldSpec]:
        """Iterate the env-var-bearing leaves of this configuration schema.

        Each `FieldSpec` describes one leaf field `load()` would read: every env
        var name it resolves (the owning section's `env_prefix` plus the field
        name, or its absolute aliases in priority order), its dotted Python
        path, its declared type, an isolated snapshot of its `FieldInfo` whose
        `url_unquote`, `interpolate`, and `finite` flags are resolved against
        the owning section's policies and whose `sensitive` flag reflects any
        enclosing sensitive mount, and its owning section. Built-in containers
        in the snapshot are copied, while opaque metadata values, opaque choice
        entries, and callables are shared references and must be treated as
        read-only; mutating a shared opaque object can still affect matching,
        rendering, or loading where it is read. Literal defaults follow their
        existing deep-copy contract, so an uncopyable literal default raises
        `TypeError` during iteration. Mutating a copied snapshot container or
        snapshot attribute cannot change the class's schema, loading,
        redaction, `describe()`, or generated `.env.example`. The root class's
        `env_selector_var` is not a field and is never yielded.

        Args:
            recursive: Whether to descend into nested `DotEnvConfig` sections
                (default `True`). With `False`, nested fields are omitted
                entirely — unlike `describe(recursive=False)`, no opaque
                section row is fabricated, because a section class is not an
                environment variable `load()` ever reads.

        Yields:
            One `FieldSpec` per leaf, in declaration order.

        Raises:
            TypeError: If *recursive* is not a `bool` (checked eagerly at call
                time, before the generator is created), or if a literal default
                cannot be deep-copied when its spec is iterated.
            ValueError: If the config tree contains a cyclic nested section.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.

        Example:
            ```python
            for spec in AppConfig.iter_fields():
                print(spec.env_var, spec.dotted_name, spec.required)
            ```

        See Also:
            - [`describe_fields()`][dotenvmodel.config.DotEnvConfig.describe_fields]:
              the same leaves as formatted, redacted documentation rows rather
              than raw declarations.
        """
        _require_bool(recursive, "recursive")
        return (
            replace(spec, field_info=spec.field_info._isolated_copy())
            for spec in leaf_fields(cls, recursive=recursive, include_nested_sections=False)
        )

    @classmethod
    def env_var_names(cls, *, recursive: bool = True) -> frozenset[str]:
        """Return every environment variable name this schema's leaves read.

        Names come from the same schema walk `iter_fields()` reports: a nested
        section's leaves contribute their own prefixed names and an absolute
        `alias` appears unprefixed. A field declaring several aliases
        contributes every one of them. The root class's `env_selector_var` is
        excluded: it selects an environment and is not a value field.

        Args:
            recursive: Whether to include leaves of nested `DotEnvConfig`
                sections (default `True`). With `False`, nested sections are
                omitted, so no phantom section variable appears.

        Returns:
            The distinct env var names, as a frozenset.

        Raises:
            TypeError: If *recursive* is not a `bool`.
            ValueError: If the config tree contains a cyclic nested section.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.

        Example:
            ```python
            AppConfig.env_var_names()  # frozenset({'APP_PORT', 'APP_DEBUG'})
            ```
        """
        _require_bool(recursive, "recursive")
        return frozenset(
            name
            for spec in leaf_fields(cls, recursive=recursive, include_nested_sections=False)
            for name in spec.env_vars
        )

    @classmethod
    def env_prefixes(cls, *, recursive: bool = True) -> frozenset[str]:
        """Return the non-empty `env_prefix` values declared in this schema.

        With *recursive* true, every visited section contributes its own
        declared prefix, including a fieldless nested section — its prefix is
        still part of the tree's scope. The empty default prefix is never
        included, and this class's `env_selector_var` is not a prefix.

        Args:
            recursive: Whether to include prefixes declared by nested
                `DotEnvConfig` sections (default `True`). With `False`, only
                this class's own `env_prefix` is reported.

        Returns:
            The distinct non-empty prefixes, as a frozenset.

        Raises:
            TypeError: If *recursive* is not a `bool`.
            ValueError: If the config tree contains a cyclic nested section.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.

        Example:
            ```python
            class Section(DotEnvConfig):
                env_prefix = "APP_SECTION_"


            class AppConfig(DotEnvConfig):
                env_prefix = "APP_"
                section: Section = Field(default_factory=Section)


            AppConfig.env_prefixes()  # frozenset({'APP_', 'APP_SECTION_'})
            ```
        """
        _require_bool(recursive, "recursive")
        if not recursive:
            return frozenset({cls.env_prefix}) if cls.env_prefix else frozenset()
        return frozenset(env_schema(cls).owned_prefixes)

    def iter_sensitive_values(
        self, *, recursive: bool = True, include_dsn_credentials: bool = True
    ) -> Iterator[str]:
        """Yield the plaintext secret values this instance currently holds.

        Walks the schema leaves directly, with the same schema walk
        `env_var_names()` uses and without inspection snapshot semantics, and
        extracts the actual secret material of each leaf, so a caller can seed
        a log scrubber or a redaction filter without hand-rolling a recursive
        walk. `SecretStr`
        values yield their plaintext, a DSN yields its userinfo password and
        any sensitive `;`-params, query, or fragment credentials (and, when the
        field is `sensitive=True`, the whole URL), a `sensitive=True` string or
        collection yields its strings, and `Enum` members and typed containers
        are descended into. Non-string scalars are skipped rather than passed
        through `str()`, and mapping keys are ignored unless their declared or
        runtime type is itself secret — a sensitive `dict[str, str]` yields its
        values without leaking ordinary key names.

        Set `include_dsn_credentials=False` to seed a scrubber from `SecretStr`
        and `sensitive=True` fields alone: runtime `BaseDsn` instances then
        contribute nothing unless the field is `sensitive=True`, in which case
        only the whole URL is yielded, never its credential substrings. The
        flag governs credential extraction from runtime `BaseDsn` instances
        only; `SecretStr` and plain `sensitive=True` values are unaffected.

        Each value is yielded once, in first-seen traversal order (for `set`
        and `frozenset` fields, element order follows Python iteration order).
        Empty strings are skipped; a whitespace-only secret is real secret
        material and is kept. The walk is pure — it logs nothing, performs no
        I/O, and coerces no values — and it is safe on a bare or partially
        populated instance: unset fields and absent nested sections are
        skipped. Only declared fields are inspected, never `post_load()`-computed
        attributes.

        A section instance extracted from a `Field(sensitive=True)` mount
        (`app.creds`) keeps that mount's secrecy, so calling this on the
        section itself yields its own values, and a section grafted under a
        non-sensitive field of another config (`other.creds = app.creds`) still
        contributes them to that config's walk.

        !!! warning "The yielded values are plaintext"
            Feed them straight into your scrubber and never log, persist, or
            embed them in error messages. Scrubber ordering and length policy
            are yours: this method applies no length bound and does not sort by
            length, so a scrubber that replaces longer secrets first must sort
            these itself.

        Args:
            recursive: Whether to descend into nested `DotEnvConfig` sections
                (default `True`). With `False`, only this class's own leaf
                values are inspected.
            include_dsn_credentials: Whether to extract credential substrings
                (userinfo password, `;`-params, query, fragment values) from
                runtime `BaseDsn` values (default `True`). With `False`, a DSN
                yields only its whole URL when its field is `sensitive=True`.

        Yields:
            Each distinct non-empty plaintext secret string, in first-seen
            traversal order.

        Raises:
            TypeError: If `recursive` or `include_dsn_credentials` is not a
                `bool`. Both arguments are validated eagerly, before iteration
                starts.
            ValueError: If the config tree contains a cyclic nested section.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.

        Example:
            ```python
            config = AppConfig.load()
            secrets = list(config.iter_sensitive_values())
            # Hand `secrets` to your scrubber; never log the list itself.
            # Or seed it from SecretStr/sensitive fields only:
            secrets = list(config.iter_sensitive_values(include_dsn_credentials=False))
            ```

        See Also:
            - [`iter_fields`][dotenvmodel.config.DotEnvConfig.iter_fields]: The
              schema this walk is driven by.
        """
        _require_bool(recursive, "recursive")
        if not isinstance(include_dsn_credentials, bool):
            raise TypeError(
                f"include_dsn_credentials must be bool, got {type(include_dsn_credentials).__name__}"
            )
        return self._iter_sensitive_values(
            recursive=recursive, include_dsn_credentials=include_dsn_credentials
        )

    def _iter_sensitive_values(
        self, *, recursive: bool, include_dsn_credentials: bool
    ) -> Iterator[str]:
        """Run the sensitive-value walk behind the eager `iter_sensitive_values()` check."""
        seen: set[str] = set()
        # An instance extracted from a sensitive mount resolves its own leaves
        # as sensitive, exactly as the mount's schema walk does for the root.
        specs: Iterator[FieldSpec] = leaf_fields(
            type(self),
            recursive=recursive,
            include_nested_sections=False,
            inherited_sensitive=self._inherited_sensitive,
        )
        for spec in specs:
            # A bare instance, or a partially populated one, has no attribute
            # for a field (or for an intermediate section): `getattr` defaults
            # to None and the `None` check below skips that leaf.
            in_sensitive_field = spec.field_info.sensitive
            value: object = self
            for attribute in spec.field_path:
                value = getattr(value, attribute, None)
                # A grafted section keeps the sensitivity of the mount it was
                # extracted from, even when this config mounts it publicly.
                if (
                    not in_sensitive_field
                    and isinstance(value, DotEnvConfig)
                    and value._inherited_sensitive
                ):
                    in_sensitive_field = True
            if value is None:
                continue
            for secret in iter_secret_strings(
                value,
                spec.field_type,
                in_sensitive_field=in_sensitive_field,
                include_dsn_credentials=include_dsn_credentials,
            ):
                if secret not in seen:
                    seen.add(secret)
                    yield secret

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type: Any, handler: Any) -> Any:
        """Embed this config as a Pydantic v2 field without a runtime dependency.

        A field may be validated from a config instance or from a field-name
        mapping. A mapping is resolved hermetically through
        ``load(overrides=...)`` with every load knob pinned, so ambient ``ENV``,
        ``DOTENV_DIR``, ``.env`` files, and class-level selectors never affect
        validation. The builder is imported inside the hook, which Pydantic
        calls only while assembling a model schema.
        """
        from dotenvmodel._pydantic import config_core_schema

        return config_core_schema(cls, handler)

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: Any, handler: Any) -> Any:
        """Describe the validation or serialization JSON Schema of this config."""
        from dotenvmodel._pydantic import config_json_schema

        return config_json_schema(schema, handler)

    @classmethod
    def describe(
        cls,
        output_format: Literal["table", "markdown", "json", "html", "dotenv"] = "table",
        output: str | Path | None = None,
        line_ending: str | None = None,
        *,
        truncate: bool | None = None,
        recursive: bool = True,
        heading_level: int = 2,
        group_by_section: bool = False,
        include_validators: bool = True,
    ) -> str:
        """
        Generate documentation describing this configuration class.

        Shows all environment variables, their types, whether they're required,
        default values, descriptions, and validation constraints.

        Args:
            output_format: Output format - "table" (ASCII), "markdown", "json", "html", or "dotenv"
            output: Optional file path to save the output to
            line_ending: Line ending to use (e.g., "\\n", "\\r\\n", "\\r").
                If None, uses platform default (os.linesep)
            truncate: Whether to truncate long values, descriptions, and
                constraints. `None` (the default) truncates for `table` and
                `markdown` and renders full values for `json`, `dotenv`, and
                `html`; `True` forces truncation everywhere; `False` renders
                full values everywhere, including the table's column widths.
                A declared `Field(example=...)` is never truncated by this
                flag: only the ASCII table caps the example column at its
                width, and `False` removes even that cap.
            recursive: Whether to descend into nested `DotEnvConfig` fields
                (default `True`). Nested leaves are flattened with dotted
                `field_name` paths and each renders its own env var, computed
                with the nested class's own `env_prefix`. `False` preserves
                the shallow one-row-per-field output.
            heading_level: Root Markdown heading depth, 1-6 (default 2). Only
                affects `markdown` output; out-of-range or non-int values are
                rejected in every format.
            group_by_section: Group fields by their nested section, emitting a
                heading per section in `markdown` output and a
                `# Section: <dotted>` banner in `dotenv` output. Only changes
                output with `recursive=True`. Only supported for those two formats.
            include_validators: Whether `validator=<name>` entries appear in
                the constraints column. `False` hides internal hook names.

        Returns:
            Formatted string describing the configuration

        Raises:
            TypeError: If the receiving class is not a concrete `DotEnvConfig`
                subclass, `heading_level` is not an `int`, or any boolean
                option (`truncate` when not None, `recursive`,
                `group_by_section`, `include_validators`) is not a `bool`.
            ValueError: If output_format is not recognized, `heading_level` is
                outside 1-6, `group_by_section` is requested for a format
                without section headings, or Markdown grouping would exceed
                level 6. An unrecognized format is rejected before layout
                validation, the schema walk, factory calls, or output writes.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded

        Example:
            ```python
            class AppConfig(DotEnvConfig):
                port: int = Field(default=8000, ge=1, le=65535, description="Server port")
                debug: bool = Field(default=False, description="Enable debug mode")

            # Print to console
            print(AppConfig.describe())

            # Save markdown to file
            AppConfig.describe(output_format="markdown", output="docs/config.md")

            # Embed in a larger docs page without competing with its `##` headings
            AppConfig.describe(output_format="markdown", heading_level=3)

            # Lossless dotenv view (documents every declaration without deduplicating;
            # use AppConfig.generate_env_example(output=".env.example") for templates)
            AppConfig.describe(output_format="dotenv")

            # Use Unix line endings regardless of platform
            AppConfig.describe(output_format="markdown", line_ending="\\n")

            # Use Windows line endings
            AppConfig.describe(output_format="markdown", line_ending="\\r\\n")

            # Render every value in full, even in the table format
            AppConfig.describe(truncate=False)
            ```
        """
        from dotenvmodel.describe import describe_single

        return describe_single(
            cls,
            output_format=output_format,
            output=output,
            line_ending=line_ending,
            truncate=truncate,
            recursive=recursive,
            heading_level=heading_level,
            group_by_section=group_by_section,
            include_validators=include_validators,
        )

    @classmethod
    def describe_fields(
        cls,
        *,
        recursive: bool = True,
        truncate: bool = False,
        dotenv: bool = False,
        include_validators: bool = True,
    ) -> "list[FieldDescription]":
        """Return this schema's fields as formatted, redacted documentation rows.

        The data form of `describe()`: the same rows every renderer receives,
        for tooling that builds its own document, table, or schema page instead
        of parsing rendered text. Values are display-ready, so a sensitive
        field's default, choices, and type members are already masked.

        Args:
            recursive: Whether to descend into nested `DotEnvConfig` fields
                (default `True`), emitting one row per nested leaf with a
                dotted `field_name`. With `False`, a nested section renders as
                one opaque row whose `type_name` names the section class,
                matching `describe(recursive=False)`. This differs from
                `iter_fields(recursive=False)`, which omits nested sections
                entirely because a section class is not an environment
                variable `load()` reads.
            truncate: Whether to cap long descriptions, defaults, and
                constraints (default `False`, so rows are complete). Only the
                ASCII table renders that cap as a column width; `example` is
                never truncated.
            dotenv: Render values in the form a `.env` file loads back rather
                than in display form, matching `describe(output_format="dotenv")`
                (default `False`).
            include_validators: Whether `validator=<name>` entries appear in
                `constraints` (default `True`). `False` keeps internal hook
                names out of a generated document.

        Returns:
            One immutable [`FieldDescription`][dotenvmodel.describe.formatters.FieldDescription]
            per rendered row, in declaration order.

        Raises:
            TypeError: If `recursive`, `truncate`, `dotenv`, or
                `include_validators` is not a `bool`. `truncate` is strictly a
                `bool` here (`None` is rejected).
            ValueError: If the config tree contains a cyclic nested section.
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded.

        See Also:
            - [`iter_fields()`][dotenvmodel.config.DotEnvConfig.iter_fields]:
              the raw typed `FieldSpec` leaves, including the declaration
              itself, for callers that need more than rendered text.

        Example:
            ```python
            for row in AppConfig.describe_fields():
                print(row.env_var, row.type_name, row.required, row.env_vars)
            ```
        """
        _require_bool(recursive, "recursive")
        _require_bool(truncate, "truncate")
        _require_bool(dotenv, "dotenv")
        _require_bool(include_validators, "include_validators")
        # Function-local import, as describe() and generate_env_example() do:
        # the describe package is only needed by callers that ask for it.
        from dotenvmodel.describe.formatters import describe_class

        _, _, fields = describe_class(
            cls,
            truncate=truncate,
            recursive=recursive,
            dotenv=dotenv,
            include_validators=include_validators,
        )
        return fields

    @classmethod
    def generate_env_example(
        cls,
        output: str | Path | None = None,
        *,
        recursive: bool = True,
        line_ending: str | None = None,
        comment_required: bool = False,
        include_header: bool = True,
        include_descriptions: bool = True,
        include_examples: bool = True,
        include_validators: bool = True,
        group_by_section: bool = False,
    ) -> str:
        """
        Generate a .env.example file for onboarding new developers.

        This creates a template file showing all environment variables with:
        - Comments describing each field
        - Type and constraint information
        - Example values
        - Required vs optional fields

        A primary environment variable that several declarations share — a
        nested section and a root, two fields of one flattened config, or the
        same section reused twice — is written once. Compatible declarations
        reconcile into one entry with the safest sensitivity and requiredness,
        so copying the template to `.env` produces no duplicate keys;
        incompatible ones raise `ValueError` before anything is written.

        Args:
            output: Optional file path to save the .env.example to (e.g., ".env.example")
            recursive: Whether to descend into nested `DotEnvConfig` fields
                (default `True`) and emit each nested leaf's real env var.
            line_ending: Line ending to use. If None, uses platform default.
            comment_required: Render required fields' value lines commented out
                (`# VAR=`) instead of active (`VAR=`).
            include_header: Whether to emit the `# Configuration for ...` banner.
            include_descriptions: Whether field description comments appear
                above each variable. Type and constraint comments are always
                emitted.
            include_examples: Whether generic and author-declared `# Example:`
                hint lines appear. A sensitive field's masked placeholder
                value line (e.g. `# API_KEY=your_secret_here`) is kept either
                way, so disabling examples never reveals secret material.
            include_validators: Whether `validator=<name>` entries appear in the
                constraints comment.
            group_by_section: Emit a `# Section: <dotted>` banner before each
                nested section. Only has an effect with `recursive=True`.

        Returns:
            .env.example file content

        Raises:
            TypeError: If a boolean option (`recursive`, `comment_required`,
                `include_header`, `include_descriptions`, `include_examples`,
                `include_validators`, `group_by_section`) is not a `bool`.
                Validated before rendering or writing `output`.
            ValueError: If two declarations of one env var cannot be reconciled
            TypeAliasResolutionError: If a field annotation contains a type
                alias that cannot be expanded

        Example:
            ```python
            class AppConfig(DotEnvConfig):
                port: int = Field(default=8000, ge=1, le=65535, description="Server port")
                api_key: str = Field(description="API key for external service")
                debug: bool = Field(default=False, description="Enable debug mode")

            # Generate and save .env.example
            AppConfig.generate_env_example(output=".env.example")

            # Or print to console
            print(AppConfig.generate_env_example())

            # Keep required variables unset until real values are supplied
            AppConfig.generate_env_example(comment_required=True)

            # Output:
            # # Configuration for AppConfig
            #
            # # Server port
            # # Type: int | Constraints: ge=1, le=65535
            # # PORT=8000
            #
            # # API key for external service
            # # Type: str
            # # Example: API_KEY=your_value_here
            # # API_KEY=
            # ...
            ```
        """
        from dotenvmodel.describe import generate_env_example

        return generate_env_example(
            cls,
            output=output,
            recursive=recursive,
            line_ending=line_ending,
            comment_required=comment_required,
            include_header=include_header,
            include_descriptions=include_descriptions,
            include_examples=include_examples,
            include_validators=include_validators,
            group_by_section=group_by_section,
        )
