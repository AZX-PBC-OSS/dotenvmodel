"""Environment variable and .env file reading, plus load-parameter resolution."""

import errno
import io
import logging
import os
import re
import stat
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values

from dotenvmodel._constants import (
    DOTENV_DIR,
    DOTENV_LOAD_LOCAL,
    DOTENV_OVERRIDE,
    DOTENV_READ_DOTFILES,
    DOTENV_READ_ENVIRON,
    ENV,
    LOGGER_NAME,
)
from dotenvmodel.fields import FieldInfo, normalize_aliases

# Module-level logger
logger = logging.getLogger(LOGGER_NAME)

_TRUTHY = frozenset(("true", "1", "yes", "on"))
_FALSY = frozenset(("false", "0", "no", "off"))


@dataclass(frozen=True, kw_only=True)
class LoadParams:
    """Resolved load settings for config loading and namespace diagnostics.

    Shared by `load()` / `reload()` / `cached()`, the two single-field entry
    points `load_field()` / `load_field_with_source()`, and the
    `inspect_env_vars()` / `find_unknown_env_vars()` scans.

    Every behavior knob follows the same three-tier model: an explicit
    (non-`None`) argument wins, then the well-known environment variable,
    then the documented default. Instances record the *resolved* values —
    booleans are never `None`, and `env_dir` is the resolved base
    directory (explicit argument > `DOTENV_DIR` > cwd at load time) — so a
    bare `reload()` repeats exactly what the previous load did, even across
    cwd changes.

    Construction is keyword-only: a future knob cannot silently break
    positional constructions, because there are none.

    Attributes:
        env: Environment name selecting the `.env.{env}` files.
        override: Whether the merged dotfile layer beats the process
            environment (default `False` — the process environment wins).
        env_dir: Resolved base directory for `.env` files.
        read_dotfiles: Whether `.env` files are read at all.
        read_environ: Whether the process environment is read as a value
            source at all (default `True`). When `False`, `os.environ` is
            excluded from per-field lookup, from the dotfile-value
            interpolation base, and from the string-default interpolation
            base — fields resolve from the dotfile cascade and defaults
            only.
        load_local: Whether `.local` files are included (default skips
            them when `env` is `"test"`).
    """

    env: str
    override: bool
    env_dir: Path
    read_dotfiles: bool
    read_environ: bool = True
    load_local: bool


@dataclass(frozen=True, repr=False)
class DotenvLayer:
    """The `.env` values for one read — the merged cascade or one explicit file.

    Attributes:
        values: Key/value pairs; in a cascade read a later (more specific)
            file wins, and bare keys (`KEY` with no `=`) are left unset —
            python-dotenv's `load_dotenv()` skips them too, so a bare key
            never satisfies a field with `""`. Each value is interpolated
            unless the reader was called with `interpolate=False`.
        base_dir: The directory the values were read from — the cascade
            base directory, or the single file's parent for
            `read_env_file()`.
        files: Existing cascade candidates in cascade order, including a
            directory-named `.env` that is recorded but not parsed. For
            `read_env_file()`, `(path,)` after a successful read, or empty
            when a tolerated missing file left nothing to read.
        raw_values: The same keys holding the text *before* the
            `${VAR}` interpolation pass, so a field that opted out of
            interpolation can take the text exactly as the files wrote it
            while its siblings see `values`. Excluded from equality and
            hashing (`compare=False`); with `interpolate=False` it is the
            same dict as `values`. A non-empty snapshot is used exclusively
            for raw lookups. An empty snapshot has no raw keys to offer —
            whether captured from an empty read or omitted by a hand-built
            layer — so `values` serves as the fallback literal view.

    Note:
        `repr()` is masked by design: it shows key names and counts, never
        values — merged values may be secrets, including process-env values
        pulled in via `${VAR}` interpolation. Access `values` directly when
        you need them.

        Reading a layer never mutates the process environment. The one
        write path is the explicit `export_to_environ()` call.

        A `DotenvLayer` captures the already-merged, already-interpolated
        snapshot produced by the reader — it does not store the
        `read_environ` or `load_local` knobs used to build it. Consumers such
        as `DotEnvConfig.load_field()` and `load_field_with_source()` use a
        supplied layer verbatim: later lookup knobs do not re-read the
        cascade, drop `.local` keys already merged into it, or rewrite/undo
        interpolation already applied to `values`.
    """

    values: dict[str, str]
    base_dir: Path
    files: tuple[Path, ...]
    raw_values: dict[str, str] = field(default_factory=dict, compare=False)

    def __repr__(self) -> str:
        """Key names and counts only — merged values may be secrets."""
        keys = ", ".join(self.values)
        return (
            f"DotenvLayer(values=<{len(self.values)} keys: {keys}>, "
            f"base_dir={self.base_dir!r}, files={self.files!r})"
        )

    def export_to_environ(
        self,
        *,
        override: bool = False,
        keys: Iterable[str] | None = None,
        environ: MutableMapping[str, str] | None = None,
        interpolate: bool = True,
    ) -> tuple[str, ...]:
        """Write this layer's values into a mutable mapping — the explicit opt-in export.

        `load()`, `read_env_files()`, and `read_env_file()` never touch
        `os.environ`; this method is the only place dotenvmodel writes an
        environment mapping, and only when a caller asks. Use it when another
        part of the process — a third-party SDK, a child process, a library
        that reads `os.environ` directly — must see the merged dotfile values.

        Argument validation finishes before the first write, so a call
        rejected for invalid `override`, `interpolate`, or `keys` leaves
        *environ* exactly as it was.

        When to use:
            - Seeding `os.environ` for an SDK or child process that reads it directly
            - Copying selected cascade values into a per-call mapping

        Args:
            override: Whether to replace a key already present in *environ*
                (default `False`). With `False`, an existing key — including
                an existing empty string — is preserved and skipped.
            keys: An allowlist of names to export, or `None` (the default)
                for every entry. Names absent from the selected view are
                skipped silently, so a caller can request a fixed set from a
                layer that may be empty. A bare `str`/`bytes`/`bytearray` is
                rejected — it is almost always a mistake for a one-name list.
            environ: The mapping to write (default `os.environ`).
            interpolate: Which view to export: the interpolated `values`
                (default `True`) or the pre-interpolation `raw_values`
                (`False`). For a hand-built layer that omitted `raw_values`,
                `values` is the fallback literal view, matching
                `resolve_env_value()`; a layer read with
                `read_env_files(interpolate=False)` holds the literal text in
                both views.

        Returns:
            The names actually written, in write order — never the values,
            which may be secrets.

        Raises:
            TypeError: If `override` or `interpolate` is not a `bool`, if
                `keys` is a bare `str`/`bytes`/`bytearray`, or if an item in
                `keys` is not a non-empty `str`. Raised before any write.

        Example:
            ```python
            from dotenvmodel import read_env_files

            layer = read_env_files(env="dev")
            layer.export_to_environ()                       # existing keys win
            layer.export_to_environ(override=True)          # dotfiles win
            layer.export_to_environ(keys=["DATABASE_URL"])  # allowlist
            ```

        Note:
            Only entries stored in this layer are exported; the process
            environment itself is not merged into the target. Only written
            key names are logged, at `DEBUG`; values never reach a log record.

        See Also:
            - [`read_env_files`][dotenvmodel.loading.read_env_files]: The merged cascade this layer came from.
            - [`resolve_env_value`][dotenvmodel.loading.resolve_env_value]: The same interpolated/raw view rule, for one key.
        """
        _require_bool(override, "override")
        _require_bool(interpolate, "interpolate")
        allowlist: frozenset[str] | None = None
        if keys is not None:
            if isinstance(keys, (str, bytes, bytearray)):
                raise TypeError(
                    "keys must be an iterable of str environment-variable names, "
                    f"not a single {type(keys).__name__}"
                )
            # Materialize once: a single-pass iterable (a generator) must not be
            # consumed by validation and then found empty by the write loop.
            requested = tuple(keys)
            for key in requested:
                if not isinstance(key, str):
                    raise TypeError(
                        "keys must contain str environment-variable names, "
                        f"got {type(key).__name__}"
                    )
                if not key:
                    raise TypeError("keys must contain non-empty environment-variable names")
            allowlist = frozenset(requested)

        source = self.values if interpolate else self.raw_values or self.values
        target = os.environ if environ is None else environ

        written: list[str] = []
        for key, value in source.items():
            if allowlist is not None and key not in allowlist:
                continue
            if not override and key in target:
                continue
            target[key] = value
            written.append(key)

        if written:
            logger.debug(f"Exported {len(written)} key(s): {', '.join(written)}")
        return tuple(written)


def _empty_layer(base_dir: Path) -> DotenvLayer:
    """An empty layer whose `values` and `raw_values` are the same empty dict.

    The shape both absent-dotfile paths return: `read_env_files()` with
    `read_dotfiles=False` and `read_env_file(..., missing_ok=True)` for a
    missing file. `DotenvLayer` declares both fields as `dict[str, str]`, so an
    empty dict — not an immutable mapping proxy — is the correct empty value.
    """
    empty: dict[str, str] = {}
    return DotenvLayer(values=empty, base_dir=base_dir, files=(), raw_values=empty)


def _require_bool(value: object, name: str) -> bool:
    """Return *value* if it is strictly a `bool`; reject `1`/`"yes"` and friends.

    Type name only: a mistyped flag may be a mapping that holds real values,
    so no `repr` of it may reach the message.
    """
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _require_optional_bool(value: object, name: str) -> bool | None:
    """Return *value* when it is `None` or a strict `bool`; reject other values."""
    if value is not None and not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool or None, got {type(value).__name__}")
    return value


def _validate_load_params(params: object) -> None:
    """Reject a *params* that is not a `LoadParams` record or `None`.

    The one boundary check for every entry point that accepts an
    already-resolved record (`read_env_files()`, `resolve_env_value()`,
    `resolve_env_value_by_names()`, `DotEnvConfig.load_field()`,
    `DotEnvConfig.load_field_with_source()`, `inspect_env_vars()`, and
    `find_unknown_env_vars()`). Callers run it before the schema walk, the
    config materialisation, and any filesystem I/O. Type name only: a mistyped
    record may be a mapping that holds real values, so no `repr` of it can
    appear in the message.

    Any non-`None` boolean field on the record must be a strict `bool`.
    `None` fields are left untouched so a hand-built record can still be
    diagnosed with the `ValueError` contract.
    """
    if params is None:
        return
    if not isinstance(params, LoadParams):
        raise TypeError(
            f"params must be a LoadParams instance or None, got {type(params).__name__}"
        )
    _require_optional_bool(params.override, "params.override")
    _require_optional_bool(params.read_dotfiles, "params.read_dotfiles")
    _require_optional_bool(params.read_environ, "params.read_environ")
    _require_optional_bool(params.load_local, "params.load_local")


def _validate_dotenv_layer(dotenv_layer: object) -> None:
    """Reject a *dotenv_layer* that is not a `DotenvLayer` or `None`.

    Shared by every entry point that accepts a pre-read layer
    (`find_unknown_env_vars()`, `resolve_env_value()`,
    `resolve_env_value_by_names()`, `DotEnvConfig.load_field()`, and
    `DotEnvConfig.load_field_with_source()`). Type name only, for the same
    secret-safety reason as `_validate_load_params()`:
    a layer holds values that may be secrets.
    """
    if dotenv_layer is not None and not isinstance(dotenv_layer, DotenvLayer):
        raise TypeError(
            f"dotenv_layer must be a DotenvLayer or None, got {type(dotenv_layer).__name__}"
        )


def _validate_dotenv_layer_conflict(
    read_dotfiles: bool | None, dotenv_layer: DotenvLayer | None
) -> None:
    """Reject an explicit ``read_dotfiles=False`` paired with a *dotenv_layer*.

    Shared by `DotEnvConfig._load_field()` and `find_unknown_env_vars()`:
    explicit ``False`` contradicts a supplied layer because nothing would be
    read from it, whereas a recorded or ambient ``False`` yields to the
    supplied layer.
    """
    if read_dotfiles is False and dotenv_layer is not None:
        raise ValueError(
            "read_dotfiles=False contradicts dotenv_layer: nothing would be read from "
            "the layer. Omit one of them."
        )


def _validate_environ(environ: object, *, check_values: bool = False) -> None:
    """Reject an *environ* that is not a str-keyed mapping, without echoing values.

    Shared by `DotEnvConfig.load_field()` / `load_field_with_source()` and
    `find_unknown_env_vars()` / `inspect_env_vars()`. Keys are always checked
    because `os.environb` is a real, plausible argument that would otherwise
    fail deep inside the lookup with a bytes/str error that never mentions
    *environ*. Values are checked only when *check_values* is set: the two
    single-field entry points read them, while a diagnostics scan reports names
    only and must never touch a value it does not report.

    Raises:
        TypeError: If *environ* is neither a `Mapping` nor None, a key is not a
            `str`, or (with *check_values*) a value is not a `str`. The message
            names only the offending type: the caller may have handed over a
            mapping of real environment values.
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
        if not check_values:
            continue
        value = environ[name]
        if not isinstance(value, str):
            raise TypeError(f"environ values must be str, got {type(value).__name__}")


def _validate_environ_conflict(
    read_environ: bool | None, environ: Mapping[str, str] | None
) -> None:
    """Reject an explicit ``read_environ=False`` paired with an *environ* mapping.

    Shared by `DotEnvConfig._load_field()` and `find_unknown_env_vars()`:
    explicit ``False`` contradicts a supplied mapping because nothing would be
    read from it, whereas a recorded or ambient ``False`` yields to the mapping
    because an explicit mapping is a value source in its own right.
    """
    if read_environ is False and environ is not None:
        raise ValueError(
            "read_environ=False contradicts environ: nothing would be read from the "
            "mapping. Omit one of them."
        )


def resolve_env_name(env: str | None, *, env_selector_var: str | None = None) -> str:
    """Resolve the environment name: explicit argument > selector > `ENV` > "dev".

    When to use:
        - Called by `resolve_load_params()` and `read_env_files()` — call
          directly only if you need the same resolution without loading

    Args:
        env: Environment name, or None to consult the selector variable and
            then `ENV` (default "dev"; an empty value at either tier is
            treated as unset — the same policy `DOTENV_DIR` applies to an
            empty value).
        env_selector_var: Absolute name of a process environment variable
            that names the environment, consulted only when *env* is None.
            It sits between the explicit argument and `ENV`, so it wins over
            `ENV`; an empty value falls through to `ENV`. `env_prefix` is
            never applied — the name is used as given, like an alias.

    Returns:
        The resolved environment name.

    Raises:
        ValueError: If the resolved name is empty or contains characters
            other than alphanumerics, hyphens, and underscores — the guard
            that prevents path traversal via `env="../etc"`.
    """
    if env is None:
        selected = os.getenv(env_selector_var) if env_selector_var is not None else None
        env = selected or os.getenv(ENV) or "dev"

    if not env or not all(c.isalnum() or c in ("-", "_") for c in env):
        raise ValueError(
            "Invalid environment name. "
            "Environment names must only contain alphanumeric characters, hyphens, and underscores."
        )
    return env


def _absolutize_path(path: Path | str) -> Path:
    """Join a relative path onto the current working directory, lexically.

    No `resolve()`, no symlink following, no `..` normalization, and no
    `expanduser()` — the path is recorded exactly as spelled from the cwd.
    """
    resolved = Path(path)
    return resolved if resolved.is_absolute() else Path.cwd() / resolved


def resolve_env_dir(env_dir: Path | str | None) -> Path:
    """Resolve the `.env` base directory: explicit argument > `DOTENV_DIR` > cwd.

    The result is always absolute: a relative argument or `DOTENV_DIR`
    value is joined onto the current working directory. The join is
    lexical — no `resolve()`, no symlink following, no `..` normalization
    — so the recorded directory is exactly the path as spelled from the
    cwd at load time. Recording the absolute path is what keeps a bare
    `reload()` cwd-stable and `cached()`'s warm-path comparison from
    misjudging a relative spelling of the same directory.

    No existence check happens here. `read_env_files()` raises
    `FileNotFoundError` when it is about to read from a missing directory,
    or `NotADirectoryError` when the path exists but is not a directory;
    a `read_dotfiles=False` load must not raise for either.

    Args:
        env_dir: Explicit base directory — a `str` is accepted and converted
            to a `Path` here, the single conversion point for every
            `env_dir` acceptance site — or None to consult `DOTENV_DIR`
            (an empty value is ignored) and then the current working directory.

    Returns:
        The resolved base directory — always absolute.
    """
    if env_dir is not None:
        return _absolutize_path(env_dir)
    env_dir_str = os.getenv(DOTENV_DIR)
    if env_dir_str:
        return _absolutize_path(env_dir_str)
    return Path.cwd()


def resolve_bool(value: bool | None, env_var: str, default: bool) -> bool:
    """Resolve a boolean knob: explicit argument > env var > default.

    When to use:
        - Called by `resolve_load_params()` for every boolean parameter

    Args:
        value: Explicit `bool`, or None to consult the environment/default tiers.
        env_var: Environment variable consulted when `value` is None.
        default: Value used when the env var is unset — or unparseable.

    Returns:
        The resolved boolean.

    Raises:
        TypeError: If `value` is neither a `bool` nor `None`, or `default`
            is not a `bool`. The message names only the offending type.

    Note:
        A stray env var never raises: values are stripped, then parsed
        case-insensitively against `true/1/yes/on` and `false/0/no/off`.
        A whitespace-only value is treated as unset (returning `default`
        silently — the same policy `DOTENV_DIR` applies to an empty value);
        anything else logs a warning naming the variable but never its value,
        then falls back to `default`.
    """
    _require_optional_bool(value, "value")
    _require_bool(default, "default")
    if value is not None:
        return value
    raw = os.getenv(env_var)
    if raw is None:
        return default
    lowered = raw.strip().lower()
    if not lowered:
        return default
    if lowered in _TRUTHY:
        return True
    if lowered in _FALSY:
        return False
    logger.warning(
        f"Invalid boolean value for {env_var}; expected one of "
        f"true/1/yes/on or false/0/no/off (case-insensitive). Using default {default!r}."
    )
    return default


def resolve_load_params(
    env: str | None = None,
    *,
    env_selector_var: str | None = None,
    override: bool | None = None,
    env_dir: Path | str | None = None,
    read_dotfiles: bool | None = None,
    read_environ: bool | None = None,
    load_local: bool | None = None,
) -> LoadParams:
    """Resolve every `load()` behavior knob into a `LoadParams` record.

    Each knob follows the tier model documented on `LoadParams` — explicit
    argument > environment variable > default:

    | Knob | Argument | Env var | Default |
    |---|---|---|---|
    | Environment name | `env` | `ENV` | `"dev"` |
    | Base directory | `env_dir` | `DOTENV_DIR` | cwd |
    | Dotfiles beat process env | `override` | `DOTENV_OVERRIDE` | `False` |
    | Read dotfiles at all | `read_dotfiles` | `DOTENV_READ_DOTFILES` | `True` |
    | Read the process environment | `read_environ` | `DOTENV_READ_ENVIRON` | `True` |
    | Include `.local` files | `load_local` | `DOTENV_LOAD_LOCAL` | `False` iff resolved env is `"test"` (case-insensitive) |

    The `load_local` default skips `.env.local` / `.env.{env}.local` when
    the resolved environment is `"test"` (case-insensitive). This extends
    the Next.js / dotenv-flow rule — which skips only `.env.local` in test
    and still loads `.env.{env}.local` — to all `.local` files, because a
    gitignored `.env.test.local` must not decide test outcomes either;
    `.env.{env}` itself is still read in every environment.

    `env_selector_var` names an alternative selector variable for the
    environment-name tier: when `env` is None it is consulted first, ahead of
    `ENV` and `"dev"` (see `resolve_env_name`). It is a class-level setting,
    not a `DotEnvConfig.load()` argument, so `load()` supplies it from the
    config class.

    `read_environ=False` excludes `os.environ` as a *value* source only:
    the knob channel itself (`ENV`, `env_selector_var`, `DOTENV_DIR`,
    `DOTENV_OVERRIDE`, `DOTENV_READ_DOTFILES`, `DOTENV_READ_ENVIRON`,
    `DOTENV_LOAD_LOCAL`) still resolves from the process environment.

    Args:
        env: Environment name, or None for the selector/`ENV` tier.
        env_selector_var: Absolute name of a selector variable that takes
            precedence over `ENV` when `env` is None.
        override: Whether dotfiles beat the process env, or None for the tier.
        env_dir: Base directory, or None for the tier.
        read_dotfiles: Whether to read dotfiles at all, or None for the tier.
        read_environ: Whether to read the process environment as a value
            source, or None for the tier.
        load_local: Whether to include `.local` files, or None for the tier.

    Returns:
        The fully resolved `LoadParams`.

    Raises:
        TypeError: If `override`, `read_dotfiles`, `read_environ`, or
            `load_local` is neither a `bool` nor `None`; validated before
            `env` resolution or any filesystem access.
        ValueError: If the resolved environment name is invalid (see
            `resolve_env_name`).

    See Also:
        - [`DotEnvConfig.load`][dotenvmodel.config.DotEnvConfig.load]: Consumes these params.
        - [`LoadParams`][dotenvmodel.loading.LoadParams]: The record type.
    """
    _require_optional_bool(override, "override")
    _require_optional_bool(read_dotfiles, "read_dotfiles")
    _require_optional_bool(read_environ, "read_environ")
    _require_optional_bool(load_local, "load_local")
    resolved_env = resolve_env_name(env, env_selector_var=env_selector_var)
    return LoadParams(
        env=resolved_env,
        override=resolve_bool(override, DOTENV_OVERRIDE, default=False),
        env_dir=resolve_env_dir(env_dir),
        read_dotfiles=resolve_bool(read_dotfiles, DOTENV_READ_DOTFILES, default=True),
        read_environ=resolve_bool(read_environ, DOTENV_READ_ENVIRON, default=True),
        load_local=resolve_bool(
            load_local, DOTENV_LOAD_LOCAL, default=resolved_env.lower() != "test"
        ),
    )


@dataclass(frozen=True, slots=True)
class _ResolvedEnvValue:
    """One process-env / dotfile lookup, with the matched alias and winning layer.

    ``env_var_name`` is the alias that supplied ``raw_value`` (or the primary
    name when no layer carries any of the aliases, so missing-field errors
    still report the primary name). ``source`` names the winning layer —
    ``"environ"`` for the process environment, ``"dotenv"`` for the merged
    dotfile layer — and is `None` exactly when neither layer carries any alias
    (so `raw_value` is `None` too). ``env_var_name`` is used transiently for
    diagnostics and ``ValidatorContext`` attribution while ``field_sources``
    records the winning layer, which is why the resolver returns both rather
    than flattening every win to a bare string.
    """

    env_var_name: str
    raw_value: str | None
    source: Literal["environ", "dotenv"] | None


def _resolve_env_value_with_source(
    env_var_names: Sequence[str],
    *,
    dotenv_layer: DotenvLayer | None = None,
    params: LoadParams | None = None,
    override: bool | None = None,
    read_environ: bool | None = None,
    environ: Mapping[str, str] | None = None,
    interpolate: bool = True,
) -> _ResolvedEnvValue:
    """Resolve a field's env-var aliases and report both matched name and winning layer.

    The single implementation of the source-layer-first, alias-order-second
    precedence rule shared by `resolve_env_value`, `resolve_env_value_by_names`,
    field loading, and `load_field()`. Returning both the matched alias and the
    winning layer guarantees provenance, diagnostics, and public helpers can
    never drift apart.
    """
    if isinstance(env_var_names, str) or not isinstance(env_var_names, Sequence):
        raise TypeError(
            "env_var_names must be a sequence of environment-variable names, "
            f"got {type(env_var_names).__name__}"
        )
    names = tuple(env_var_names)
    if not names:
        raise ValueError("env_var_names must contain at least one environment-variable name")

    # Boundary checks after the `env_var_names` one, so an invalid name list
    # keeps reporting itself first whatever else the caller mistyped.
    _validate_load_params(params)
    _validate_dotenv_layer(dotenv_layer)
    _require_optional_bool(override, "override")
    _require_optional_bool(read_environ, "read_environ")
    _require_bool(interpolate, "interpolate")

    effective_override = (
        override if override is not None else (params.override if params is not None else False)
    )
    effective_read_environ = (
        read_environ
        if read_environ is not None
        else (params.read_environ if params is not None else True)
    )

    environ_source = (
        (os.environ if environ is None else environ) if effective_read_environ else None
    )
    # A reader-produced layer always carries a raw snapshot; a hand-built one
    # may omit it, in which case `values` is the best available literal view.
    file_source = (
        (dotenv_layer.values if interpolate else dotenv_layer.raw_values or dotenv_layer.values)
        if dotenv_layer is not None
        else None
    )
    # Layer order, then alias order within each layer: the whole
    # higher-priority layer is exhausted before the lower layer is read.
    layers: tuple[tuple[Literal["environ", "dotenv"], str, Mapping[str, str] | None], ...] = (
        (("dotenv", "dotfile layer", file_source), ("environ", "process env", environ_source))
        if effective_override
        else (("environ", "process env", environ_source), ("dotenv", "dotfile layer", file_source))
    )

    for source, label, mapping in layers:
        if mapping is None:
            continue
        for name in names:
            value = mapping.get(name)
            if value is not None:
                # Log the source only, never the value — it may be a secret.
                logger.debug(f"{name}: resolved from {label}")
                return _ResolvedEnvValue(name, value, source)

    logger.debug(f"{' / '.join(names)}: unset in every layer")
    return _ResolvedEnvValue(names[0], None, None)


def resolve_env_value_by_names(
    env_var_names: Sequence[str],
    *,
    dotenv_layer: DotenvLayer | None = None,
    params: LoadParams | None = None,
    override: bool | None = None,
    read_environ: bool | None = None,
    environ: Mapping[str, str] | None = None,
    interpolate: bool = True,
) -> tuple[str, str | None]:
    """Resolve a field's env-var aliases with source-layer-first precedence.

    The multi-alias form of `resolve_env_value`: one field may declare several
    env var names (for example during a zero-downtime rename), and the first
    one *present* wins. Layer priority is settled before alias priority —
    every name in the higher-priority source is tried, in declaration order,
    before the lower-priority source is consulted at all. A committed `.env`
    value for a fallback alias therefore never silently outranks a primary
    alias set in the process environment (or vice versa under
    `override=True`).

    Presence, not truthiness, stops the search: an explicit `""` in a
    higher layer or an earlier alias is a present value and suppresses the
    layers/aliases after it, exactly as `resolve_env_value` treats one empty
    value.

    Args:
        env_var_names: The field's env var names in priority order — the
            aliases as declared, or the prefixed field name when unaliased.
            Must contain at least one name.
        dotenv_layer: The merged dotfile layer, or None for no file layer.
        params: Resolved load parameters supplying the defaults for
            `override` and `read_environ`.
        override: Whether the dotfile layer beats the process environment.
            When None, falls back to `params.override`, then `False`.
        read_environ: Whether the process environment is consulted at all.
            When None, falls back to `params.read_environ`, then `True`.
        environ: Mapping to read instead of `os.environ`; ignored entirely
            when the effective `read_environ` is false.
        interpolate: Which dotfile view to read — the interpolated merged
            values (default `True`) or the pre-interpolation merged text.

    Returns:
        The name that provided the winning value and that value. When no
        layer names any of the variables, returns the first name and None,
        so a missing-field error still reports the primary name.

    Raises:
        TypeError: If *env_var_names* is a single string or not a sequence,
            *params* is not a `LoadParams` instance or None,
            *dotenv_layer* is not a `DotenvLayer` or None, a non-`None`
            boolean field of *params* is not a `bool`, or *override*,
            *read_environ*, or *interpolate* is not a `bool` (or `None` for
            the optional knobs). The message names only the offending type,
            never the value.
        ValueError: If *env_var_names* is empty.
    """
    resolved = _resolve_env_value_with_source(
        env_var_names,
        dotenv_layer=dotenv_layer,
        params=params,
        override=override,
        read_environ=read_environ,
        environ=environ,
        interpolate=interpolate,
    )
    return resolved.env_var_name, resolved.raw_value


def resolve_env_value(
    env_var_name: str,
    *,
    dotenv_layer: DotenvLayer | None = None,
    params: LoadParams | None = None,
    override: bool | None = None,
    read_environ: bool | None = None,
    environ: Mapping[str, str] | None = None,
    interpolate: bool = True,
) -> str | None:
    """Resolve one variable across the process environment and the dotfile layer.

    The single-precedence rule every `DotEnvConfig` field lookup uses, exposed
    for callers that need the same answer outside a load. Pure and
    side-effect-free: it reads `os.environ` (or the supplied mapping) and the
    already-merged layer, never the filesystem, and logs the winning source
    only — never the value, which may be a secret. Both `resolve_env_value`
    (one name) and `resolve_env_value_by_names` (ordered alias sequence) are
    public wrappers around the same private `_resolve_env_value_with_source`
    lookup engine that `DotEnvConfig` field loading calls directly to learn
    both the matched alias and the winning layer.

    Precedence:
        - default (`override` false): process environment -> dotfile layer -> `None`
        - `override=True`: dotfile layer -> process environment -> `None`
        - `read_environ=False`: dotfile layer only (`override` is moot —
          there is no process-env layer to promote or demote)

    An empty string is a present value and wins according to the same rule;
    `None` alone means "unset in that layer".

    When to use:
        - To apply dotenvmodel's cascade precedence without loading a config
        - In tests, with an explicit `environ` mapping, to resolve hermetically

    Args:
        env_var_name: The environment variable name to resolve.
        dotenv_layer: The merged dotfile layer, or None for no file layer.
            Files are never read implicitly.
        params: Resolved load parameters supplying the defaults for
            `override` and `read_environ`.
        override: Whether the dotfile layer beats the process environment.
            When None, falls back to `params.override`, then `False`.
        read_environ: Whether the process environment is consulted at all.
            When None, falls back to `params.read_environ`, then `True`.
        environ: Mapping to read instead of `os.environ`; ignored entirely
            when the effective `read_environ` is false.
        interpolate: Which dotfile view to read — the interpolated merged
            values (default `True`) or the pre-interpolation merged text
            (`False`). A layer read with `interpolate=False` holds the literal
            text in both views. When a layer carries a raw snapshot
            (`raw_values` non-empty), `interpolate=False` reads it exclusively;
            an empty snapshot has no raw keys to offer, so `values` is the
            fallback literal view (including for a hand-built layer that
            omitted the snapshot).

    Returns:
        The winning raw value, or None when no layer has the variable.

    Raises:
        TypeError: If *params* is not a `LoadParams` instance or None,
            *dotenv_layer* is not a `DotenvLayer` or None, a non-`None`
            boolean field of *params* is not a `bool`, or *override*,
            *read_environ*, or *interpolate* is not a `bool` (or `None` for
            the optional knobs). The message names only the offending type,
            never the value.

    Example:
        ```python
        layer = DotenvLayer(values={"PORT": "9000"}, base_dir=Path("/srv"), files=())
        resolve_env_value("PORT", dotenv_layer=layer, environ={})
        # '9000'
        resolve_env_value("PORT", dotenv_layer=layer, override=True, environ={"PORT": "8000"})
        # '9000'
        ```

    See Also:
        - [`DotEnvConfig.load`][dotenvmodel.config.DotEnvConfig.load]: Loads a
          whole config through this rule.
        - [`resolve_env_value_by_names`][dotenvmodel.loading.resolve_env_value_by_names]:
          The multi-alias form that also reports the matched name.
        - [`LoadParams`][dotenvmodel.loading.LoadParams]: The resolved knobs.
    """
    return _resolve_env_value_with_source(
        (env_var_name,),
        dotenv_layer=dotenv_layer,
        params=params,
        override=override,
        read_environ=read_environ,
        environ=environ,
        interpolate=interpolate,
    ).raw_value


# python-dotenv's ${VAR} resolver (dotenv.main.resolve_variables) is internal
# API — not in dotenv.__all__ — and pyproject.toml pins python-dotenv>=1.2.4
# with no upper bound, so importing it can break at module load time on a
# future release. The helpers below replicate python-dotenv 1.2.3's resolver
# surface locally: ${VAR} and ${VAR:-default} only (no $VAR shorthand;
# unclosed ${ and a bare $ stay literal), with the default applying only when
# the name is absent from the base — a present-but-empty value wins, matching
# 1.2.3's dict.get lookup. One deliberate extension: doubling the brace that
# opens a reference (${{VAR}) escapes interpolation and yields a literal
# ${VAR}. python-dotenv has no escape form, but a generated .env.example needs
# one to carry a literal ${...} — e.g. a Path default that happens to contain
# template syntax — through a reload unchanged. Doubling the brace rather than
# the dollar keeps $${VAR} (a dollar sign followed by a reference) working.
_POSIX_VARIABLE = re.compile(
    r"""
    \$
    (?:
        (?P<escaped>\{\{)
        |
        \{
            (?P<name>[^\}:]*)
            (?::-
                (?P<default>[^\}]*)
            )?
        \}
    )
    """,
    re.VERBOSE,
)


def _resolve_reference(match: re.Match[str], base: Mapping[str, str]) -> str:
    """Resolve one ${VAR} / ${VAR:-default} match, or unescape `${{VAR}`."""
    escaped = match["escaped"]
    if escaped is not None:
        # The match consumed `${{`; the literal it denotes is `${`. Matching
        # only the introducer (not through the closing brace) keeps the escape
        # exactly invertible, including for an unclosed `${` in a literal.
        return "${"
    default = match["default"]
    return base.get(match["name"], default if default is not None else "")


def interpolate_value(text: str, base: Mapping[str, str]) -> str:
    """Resolve the ``${VAR}`` / ``${VAR:-default}`` references in one string.

    The single interpolation entry point: ``.env`` file values (via
    `read_env_files`) and literal string field defaults (via
    `DotEnvConfig.load`) both resolve through this function, so every
    template-bearing value shares one reference syntax and one semantics
    table. ``base`` supplies the names in lookup order (e.g. merged dotfile
    values over ``os.environ``); a name absent from it resolves to the
    ``:-`` default when one is given, else ``""`` — a present-but-empty
    value beats the ``:-`` default, plain ``dict.get`` semantics. Nothing
    else is a reference: a bare ``$``, ``$VAR`` shorthand, and an unclosed
    ``${`` stay literal. To emit a literal ``${`` in a value that
    interpolation would otherwise consume — a filesystem path, a password —
    double the brace that opens the reference: ``${{``. So ``${{X}`` is the
    literal ``${X}``, while ``$${X}`` still resolves to a literal ``$``
    followed by the resolved value; dollars not followed by ``{`` are never
    touched, so ``pa$$word`` survives unchanged. The ``${{`` escape is a
    dotenvmodel-specific extension: python-dotenv and other dotenv readers
    have no escape form, so they will not decode it — a ``.env`` file
    relying on it is not portable to other dotenv tooling.

    When to use:
        - Resolving a template-bearing string against the same base
          ``load()`` resolves string field defaults against (the merged
          dotfile values over ``os.environ``)

    Args:
        text: The string to resolve.
        base: Names to resolve references against, in lookup order.

    Returns:
        The resolved string — *text* itself, the same object, when it
        contains no ``${``, so template-free values never enter the regex
        path.

    Example:
        ```python
        interpolate_value("postgres://${HOST}/app", {"HOST": "db.internal"})
        # 'postgres://db.internal/app'
        interpolate_value("/srv/${{HOST}/data", {})
        # '/srv/${HOST}/data'  (escaped: no lookup)
        ```
    """
    # The membership guard keeps ordinary values off the regex path: most
    # strings — and nearly every field default — contain no "${" at all.
    if "${" not in text:
        return text
    parts: list[str] = []
    cursor = 0
    for match in _POSIX_VARIABLE.finditer(text):
        start, end = match.span()
        if start > cursor:
            parts.append(text[cursor:start])
        parts.append(_resolve_reference(match, base))
        cursor = end
    if cursor < len(text):
        parts.append(text[cursor:])
    return "".join(parts)


def _escape_interpolation(text: str) -> str:
    """Escape every ``${`` as ``${{`` — the exact inverse of `interpolate_value`.

    Use where a value is literal data that must survive interpolation, such as
    a `Path` default emitted into a generated ``.env.example`` file.
    """
    return text.replace("${", "${{")


def _interpolate(values: dict[str, str], *, environ: Mapping[str, str]) -> dict[str, str]:
    """Resolve ${VAR} / ${VAR:-default} references, python-dotenv 1.2.3 semantics.

    The base is built exactly like 1.2.3's resolve_variables(override=True):
    *environ* overlaid, in key order, with each key's already-resolved value
    — so an earlier key's value wins over *environ* for later references,
    while a later or self reference sees only *environ*. The caller decides
    what *environ* is (``os.environ`` for a normal read, an empty mapping
    for ``read_environ=False``); there is deliberately no silent
    ``os.environ`` default here. Unresolved references become "". Nothing
    between ${ and its closing } other than the two supported forms is a
    reference at all, so it stays literal. ``${{VAR}`` is the escape form
    (see `interpolate_value`): it yields the literal ``${VAR}`` instead of
    resolving it. Each value resolves through `interpolate_value`, the same
    single-string entry point the field-default path uses.
    """
    resolved: dict[str, str] = {}
    base: dict[str, str] = dict(environ)
    for name, value in values.items():
        resolved[name] = interpolate_value(value, base)
        base[name] = resolved[name]
    return resolved


def _interpolated_view(
    values: dict[str, str], *, read_environ: bool, interpolate: bool
) -> dict[str, str]:
    """Return the resolved view of parsed values, or the literal values when interpolation is off.

    The one place both readers decide what seeds the interpolation base: the
    process environment when `read_environ` is true, otherwise an empty base.
    With `interpolate=False` no pass runs and the caller keeps `values` itself,
    so its two views stay the same dict.
    """
    if not interpolate:
        return values
    return _interpolate(values, environ=os.environ if read_environ else {})


def _warn_on_duplicate_keys(file_path: Path, content: str) -> None:
    """Warn, per key, when one `.env` file assigns the same key more than once.

    A repeat inside a single file is almost always an accident whose earlier
    value is silently lost; the merge itself keeps python-dotenv's last-wins
    result unchanged. Only a within-file repeat is reported — a later file in
    the cascade overriding an earlier one is the intended layering, not a
    duplicate.

    python-dotenv's public `dotenv_values()` collapses a file to one value per
    key and keeps the first position, so it cannot tell a repeat from a single
    assignment. The only API that exposes each statement and its source location
    is the `dotenv.parser` tokenizer; this scanner inspects the same
    already-read `content` snapshot passed to `dotenv_values()` rather than
    re-opening `file_path`. The import is guarded so a future python-dotenv
    release that moves or drops that module degrades to a DEBUG trace and no
    warning instead of breaking this package's import.

    The warning names the key, the file, and every 1-based line where the key
    is assigned — never either value, which may be a secret. Comments and
    whitespace-only input (`key is None`), malformed statements (`error`), and
    bare keys (`value is None`, which `load_dotenv()` never sets) are not assignments, so
    they cannot be the duplicate.
    """
    try:
        # The public `dotenv` root has no binding/tokenizer API, so this is
        # the one place the package needs a python-dotenv internal. TID251 is
        # suppressed here only: there is no public equivalent that reports
        # statement line numbers.
        from dotenv.parser import parse_stream  # noqa: TID251
    except ImportError:
        logger.debug(
            f"Skipping duplicate-key scan for {file_path}: python-dotenv parser unavailable"
        )
        return

    lines_by_key: dict[str, list[int]] = {}
    for binding in parse_stream(io.StringIO(content)):
        if binding.error or binding.key is None or binding.value is None:
            continue
        original = binding.original
        leading_whitespace = original.string[: len(original.string) - len(original.string.lstrip())]
        # `Original.line` precedes whitespace consumed before the
        # statement, so blank lines must not be attributed to the key.
        line = original.line + len(re.findall(r"\r\n|\n|\r", leading_whitespace))
        lines_by_key.setdefault(binding.key, []).append(line)

    for key, lines in lines_by_key.items():
        if len(lines) > 1:
            line_list = ", ".join(str(line) for line in lines)
            logger.warning(
                f"Duplicate key {key!r} in {file_path} (lines {line_list}): "
                "the later definition wins. Remove the duplicate entry."
            )


def _parse_dotenv_file(file_path: Path) -> dict[str, str]:
    """Read one `.env` file as UTF-8, parse raw pairs, and warn on duplicate keys.

    The whole file is read into one snapshot before parsing, so a FIFO is
    opened exactly once and a concurrent rewrite cannot make the duplicate-key
    warning disagree with the parsed values. Interpolation is deferred to the
    caller's single pass over the merged layer. Bare keys (`KEY` with no `=`)
    parse as `None` and are dropped, matching `load_dotenv()`.
    """
    logger.info(f"Reading .env file: {file_path}")
    content = file_path.read_text(encoding="utf-8")
    file_values = dotenv_values(stream=io.StringIO(content), interpolate=False)
    _warn_on_duplicate_keys(file_path, content)
    return {key: value for key, value in file_values.items() if value is not None}


def read_env_files(
    env: str | None = None,
    *,
    env_dir: Path | str | None = None,
    load_local: bool | None = None,
    read_environ: bool | None = None,
    read_dotfiles: bool | None = None,
    interpolate: bool = True,
    params: LoadParams | None = None,
) -> DotenvLayer:
    """Read the cascading .env files and merge them — purely, without touching os.environ.

    The process environment is never written; the merged values are
    returned instead. Files are probed in Node.js-style cascade order and merged
    with later (more specific) files winning, regardless of any override
    policy — the override policy is applied later, once, against the whole
    merged layer (see `DotEnvConfig.load()`). To write the merged values into
    `os.environ` (or another mapping), call the returned layer's
    `export_to_environ()` explicitly.

    `params` carries the resolved settings a `load()`/`reload()` call already
    holds, so a caller using `loaded_with()` reads the cascade exactly as that
    load did instead of restating every knob. Each explicit keyword still wins
    over the record, which wins over the ambient `ENV` / `DOTENV_*` variable
    and default tiers. `read_dotfiles=False` — explicit, from *params*, or via
    `DOTENV_READ_DOTFILES=false` — skips all filesystem probing and returns an
    empty layer, so a dotfile-free deployment never needs a usable `env_dir`.

    Interpolation happens once, after the merge, and progressively in
    merged-key order: a `${VAR}` reference in a file value sees the keys
    defined earlier in the merged cascade — with their already-resolved
    values — over the process environment, so a later file can build on an
    earlier file's value, while a forward or self reference (to a key defined
    later in the merged order, or after it in the same file) sees only
    `os.environ`. With `read_environ=False` the process environment is
    excluded from this base too: references resolve against the merged
    dotfile values alone, so a variable defined only in the process
    environment resolves to `""` (or the `:-` default) just like an
    unresolved one. A reference to a variable defined only in the process
    environment still resolves in the default mode, and interpolation is
    independent of the `override` knob, which only governs per-field
    precedence afterwards. python-dotenv 1.2.3's semantics apply,
    replicated locally (`${VAR}` / `${VAR:-default}`; no `$VAR` shorthand;
    an unresolved reference becomes `""`; the `:-` default applies only
    when the name is absent from the base — a present-but-empty value wins
    over it; `${{VAR}` escapes interpolation and yields a literal
    `${VAR}`). The `${{` escape is a dotenvmodel-specific extension not
    decoded by python-dotenv or other dotenv readers, so a file relying on
    it is not portable to other dotenv tooling. Bare keys (`KEY` with no `=`)
    are left unset, matching `load_dotenv()`, which skips them.

    A key assigned more than once inside one file is reported with a
    `WARNING` naming the key, the file, and every 1-based line where it is
    assigned — never the values. The merge still keeps the last value, as
    `dotenv_values()` does; cross-file overrides are normal cascading and are
    not reported.

    The merged text before that pass is always kept in `raw_values`, so an
    opt-out can read the files' text verbatim (`DotEnvConfig.interpolate_values
    = False` or `Field(interpolate=False)` does this per field).
    `interpolate=False` is the whole-layer escape hatch: `values` then holds
    the same literal text and no pass runs, so a field that would otherwise
    interpolate also receives the file text as written. The layer records no
    reference base of its own, so later re-resolution requires a
    caller-supplied base, and a supplied `DotenvLayer` passed to `load_field()`
    is consumed verbatim.

    Probing order:
        1. `.env` (base configuration)
        2. `.env.local` (local base overrides — only when `load_local`)
        3. `.env.{env}` (environment-specific)
        4. `.env.{env}.local` (local environment overrides — only when `load_local`)

    When to use:
        - Called automatically by `DotEnvConfig.load()` — you rarely call this directly
        - Call directly if you need the merged dotfile layer without creating a config
        - For exactly one named file with no sibling probing and no `DOTENV_*`
          knobs, use `read_env_file()` instead

    Args:
        env: Environment name (e.g., "dev", "prod", "test"). If None, reads from
            the `ENV` environment variable, defaults to "dev". The class-level
            `env_selector_var` is not consulted here: `load()` resolves the
            environment (selector included) before it reads any files.
        env_dir: Custom base directory for .env files — a `str` is accepted
            and converted to a `Path`. If None, uses the `DOTENV_DIR`
            environment variable or current working directory
        load_local: Whether to include `.local` files. If None (the
            default), resolves through `DOTENV_LOAD_LOCAL` with the same
            auto rule as `load()`: skip `.local` files when the resolved
            environment is `"test"` (case-insensitive), else include them.
            When False, a present-but-skipped `.local` file is logged at
            INFO with the two restore knobs (`load_local=True` /
            `DOTENV_LOAD_LOCAL=true`)
        read_environ: Whether the process environment participates in the
            interpolation base. If None (the default), resolves through
            `DOTENV_READ_ENVIRON` (default `True`). When False, `${VAR}`
            references resolve against the merged dotfile values only —
            the knob channel (`ENV`, `DOTENV_DIR`, `DOTENV_LOAD_LOCAL`,
            `DOTENV_READ_ENVIRON` itself) still resolves from the process
            environment, since `read_environ` excludes it as a value
            source only
        read_dotfiles: Whether to read any dotfiles at all. If None (the
            default), it falls back to `params.read_dotfiles` when *params*
            is supplied, then to `DOTENV_READ_DOTFILES` (default `True`).
            When it resolves False, no file is probed and the `env_dir`
            directory check is skipped — a missing directory, or one that is
            a file, does not raise — and an empty layer is returned with
            `files == ()` and `values is raw_values`. The environment name is
            still validated
        interpolate: Whether to run the `${VAR}` interpolation pass over the
            merged layer at all (default `True`). When False, `values` holds
            the merged text exactly as the files wrote it; `raw_values`
            always does, and `read_environ` has no effect — there is no
            pass left for it to seed. This is a whole-cascade switch for
            direct callers; per-field opt-outs read `raw_values` instead
            (see `resolve_env_value`)
        params: A resolved `LoadParams` record — typically
            `config.loaded_with()` or
            `resolve_load_params(env_selector_var=Config.env_selector_var)` —
            supplying `env`, `env_dir`, `load_local`, `read_environ`, and
            `read_dotfiles` for every keyword left as `None`. When assembling
            a snapshot for `DotEnvConfig.load_field()` or
            `load_field_with_source()`, pass the same `params` here and to the
            lookup so the layer's merged `.local` files and interpolation base
            match the lookup knobs (later lookup knobs never rewrite or undo
            interpolation on an already-read `DotenvLayer`). `LoadParams.override`
            is not consulted: precedence between the process environment and
            this layer is applied by the consumer, not by the reader. *params*
            is re-validated rather than trusted: `env` goes through
            `resolve_env_name()` and `env_dir` through `resolve_env_dir()`

    Returns:
        A `DotenvLayer` with the merged values, the base directory, the
        existing cascade candidates in `files`, and the pre-interpolation
        merged text

    Raises:
        TypeError: If *params* is supplied and is not a `LoadParams` instance,
            a non-`None` boolean field of *params* is not a `bool`, or
            *load_local*, *read_environ*, or *read_dotfiles* is not a `bool`
            (or `None`), or *interpolate* is not a `bool`. Validated before
            any filesystem probing.
        ValueError: If `env` contains invalid characters (only alphanumeric,
            hyphens, and underscores allowed — prevents path traversal)
        FileNotFoundError: If dotfiles are read and the resolved base
            directory doesn't exist
        NotADirectoryError: If dotfiles are read and the resolved base
            directory exists but is not a directory — typically `DOTENV_DIR`
            or `env_dir` pointed at a `.env` file itself rather than the
            directory containing it

    Example:
        ```python
        # Merge the .env cascade for the dev environment
        layer = read_env_files(env="dev")

        # Custom directory, skipping .local files
        from pathlib import Path
        layer = read_env_files(env="prod", env_dir=Path("/app/config"), load_local=False)

        # Interpolate against the dotfiles only, never the process environment
        layer = read_env_files(env="prod", read_environ=False)

        # Keep the file text verbatim for every key
        layer = read_env_files(env="prod", interpolate=False)

        # Reuse a previous load's resolved settings
        from dotenvmodel import resolve_load_params
        layer = read_env_files(params=resolve_load_params(env="prod"))

        # Skip all filesystem probing (config comes from the process env)
        layer = read_env_files(read_dotfiles=False)
        ```

    See Also:
        - [`DotEnvConfig.load`][dotenvmodel.config.DotEnvConfig.load]: Loads config, applying its override policy against this layer.
        - [`DotenvLayer.export_to_environ`][dotenvmodel.loading.DotenvLayer.export_to_environ]: Opt into writing the merged values into a mapping.
        - [`read_env_file`][dotenvmodel.loading.read_env_file]: Read one explicit file, hermetically.
        - [`resolve_env_value`][dotenvmodel.loading.resolve_env_value]: Read one key from a layer, interpolated or as written.
        - [`get_env_var`][dotenvmodel.loading.get_env_var]: Get a single env var by field name.
    """
    _validate_load_params(params)
    _require_optional_bool(load_local, "load_local")
    _require_optional_bool(read_environ, "read_environ")
    _require_optional_bool(read_dotfiles, "read_dotfiles")
    _require_bool(interpolate, "interpolate")
    if params is not None:
        # A record fills only the knobs left unset, so one explicit keyword can
        # override a single recorded setting while the rest are reused.
        env = params.env if env is None else env
        env_dir = params.env_dir if env_dir is None else env_dir
        load_local = params.load_local if load_local is None else load_local
        read_environ = params.read_environ if read_environ is None else read_environ
        read_dotfiles = params.read_dotfiles if read_dotfiles is None else read_dotfiles

    resolved_env = resolve_env_name(env)
    logger.info(f"Loading configuration for environment: {resolved_env}")

    base_dir = resolve_env_dir(env_dir)
    logger.debug(f"Base directory for .env files: {base_dir}")

    # Same tier resolution as load(): explicit argument > params >
    # DOTENV_READ_DOTFILES > default True.
    resolved_read_dotfiles = resolve_bool(read_dotfiles, DOTENV_READ_DOTFILES, default=True)
    if not resolved_read_dotfiles:
        # Skip every filesystem probe, including the directory check below:
        # a dotfile-free deployment may have no readable env_dir at all.
        logger.debug(f"Dotfile reading disabled; skipping .env files in {base_dir}")
        return _empty_layer(base_dir)

    # is_dir(), not exists(): a regular file passes an existence check but
    # yields an empty cascade and a "No .env files found" message that names
    # the file itself — a misconfigured env_dir indistinguishable from a
    # correctly-configured empty one. Pointing DOTENV_DIR at .env rather than
    # its parent is the common spelling of that mistake.
    if not base_dir.is_dir():
        if base_dir.exists():
            logger.error(f"Environment file directory is not a directory: {base_dir}")
            raise NotADirectoryError(f"Environment file directory is not a directory: {base_dir}")
        logger.error(f"Environment file directory does not exist: {base_dir}")
        raise FileNotFoundError(f"Environment file directory does not exist: {base_dir}")

    # Same tier resolution as load(): explicit argument > DOTENV_LOAD_LOCAL
    # > the auto rule (skip .local files when the resolved env is "test",
    # matched case-insensitively).
    resolved_load_local = resolve_bool(
        load_local, DOTENV_LOAD_LOCAL, default=resolved_env.lower() != "test"
    )

    # Same tier resolution as load(): explicit argument > DOTENV_READ_ENVIRON
    # > default True. This knob — and every other DOTENV_* knob above —
    # still resolves from os.environ even when it resolves to False; the
    # False value excludes os.environ as a VALUE source (the interpolation
    # base below) only.
    resolved_read_environ = resolve_bool(read_environ, DOTENV_READ_ENVIRON, default=True)

    env_files = [base_dir / ".env"]  # Base shared configuration
    if resolved_load_local:
        env_files.append(base_dir / ".env.local")  # Local base overrides
    env_files.append(base_dir / f".env.{resolved_env}")  # Environment-specific config
    if resolved_load_local:
        env_files.append(base_dir / f".env.{resolved_env}.local")  # Local environment overrides
    else:
        # Make the skip observable: a present-but-skipped .local file is
        # exactly what a developer debugging "why isn't my local override
        # picked up in test?" needs to see, with both ways to restore it.
        for local_file in (base_dir / ".env.local", base_dir / f".env.{resolved_env}.local"):
            if local_file not in env_files and local_file.exists():
                logger.info(
                    f"Skipping {local_file}: local files are excluded for this load. "
                    "Pass load_local=True or set DOTENV_LOAD_LOCAL=true to include them."
                )

    # Deduplicate candidate paths preserving cascade order (e.g. env="local"
    # with load_local=True produces `.env.local` in both the local-base and
    # environment-specific slots).
    env_files = list(dict.fromkeys(env_files))

    logger.debug(f"Searching for .env files in order: {[str(f) for f in env_files]}")

    values: dict[str, str] = {}
    loaded_files: list[Path] = []
    for file_path in env_files:
        if not file_path.exists():
            logger.debug(f"{file_path} not found (skipping)")
            continue
        # A directory named `.env` yields no values but still counts as
        # present in `loaded_files`; only regular files and FIFOs are parsed.
        if file_path.is_file() or file_path.is_fifo():
            values.update(_parse_dotenv_file(file_path))
        loaded_files.append(file_path)

    # The merged text before the pass is the single source for opted-out
    # fields. `_interpolate` returns a new dict, so this stays untouched.
    raw_values = values

    # Interpolate in one pass over the merged layer, progressively in
    # merged-key order: a ${VAR} reference sees the keys defined earlier
    # in the merge (with their already-resolved values) over the environ
    # seed, so a later file can build on an earlier file's value, while a
    # forward or self reference sees only that seed. The seed is
    # os.environ unless read_environ resolved False, in which case the
    # file-value base is the merged dotfiles alone — deliberately
    # independent of load()'s override knob, which only governs per-field
    # precedence afterwards.
    # Unresolved references become "" (python-dotenv 1.2.3 semantics: ${VAR}
    # / ${VAR:-default} only; $VAR shorthand is not interpolated; ${{VAR}
    # escapes to a literal ${VAR}), and no None values entered the merge, so
    # none leave — every output is a str.
    values = _interpolated_view(
        raw_values, read_environ=resolved_read_environ, interpolate=interpolate
    )

    if loaded_files:
        logger.info(
            f"Successfully loaded {len(loaded_files)} file(s): "
            f"{', '.join(str(f) for f in loaded_files)}"
        )
    else:
        # Symmetric with the success message above and silent under the
        # default WARNING level: configuration injected by the process
        # environment alone is a normal deployment, not a warning.
        logger.info(f"No .env files found in {base_dir}")

    return DotenvLayer(
        values=values, base_dir=base_dir, files=tuple(loaded_files), raw_values=raw_values
    )


def read_env_file(
    path: Path | str,
    *,
    read_environ: bool = False,
    interpolate: bool = True,
    missing_ok: bool = False,
) -> DotenvLayer:
    """Read one explicit `.env` file — purely, hermetically by default, without mutating os.environ.

    The single-file counterpart to `read_env_files()`: exactly the file you
    name is read, with no sibling `.env*` probing, no `ENV` selector, and no
    `DOTENV_*` knob consulted — every option is the argument itself. Use it
    for operational scripts, preflight checks, and test harnesses that need
    one file parsed in isolation. The result is a `DotenvLayer` that
    `resolve_env_value()` accepts like any other.

    The path is absolutized lexically: a relative spelling is joined onto the
    current working directory with no `resolve()`, no symlink following, no
    `..` normalization, and no `expanduser()` — the same rule `env_dir`
    follows. `base_dir` is that path's parent and `files` holds the path as
    spelled (absolute), so a symlink to a file keeps its lexical link path in
    the metadata while the target's content is parsed. A relative path whose
    parent is `..` keeps the `..` component.

    Interpolation happens once, progressively in file-key order: a `${VAR}`
    reference sees the keys defined earlier in the same file, with their
    already-resolved values, over the process environment. The process
    environment seeds only that interpolation base and is never merged into
    `values`, so a key defined in the file always carries the file's value in
    `values`, whatever `read_environ` is. `read_environ=False` (the default)
    excludes `os.environ` from the base entirely: a reference to a variable
    defined only in the process environment resolves to `""` (or its `:-`
    default). This knob is a plain `bool`, completely decoupled from
    `DOTENV_READ_ENVIRON` — an ambient value of that variable (valid or not)
    is ignored without a warning. `raw_values` always keeps the parsed text
    before the pass, so an opted-out lookup
    (`resolve_env_value(..., interpolate=False)`) reads the file exactly as
    written. The `${VAR}` / `${VAR:-default}` syntax and the `${{VAR}` escape
    are the same ones `read_env_files()` implements.

    A key assigned more than once in the file is reported with one `WARNING`
    per key, naming the key, the file, and every 1-based line — never the
    values. Bare keys (`KEY` with no `=`) are left unset. Leading UTF-8 BOM,
    quoting, escapes, `export` prefixes, and inline comments are handled by
    `python-dotenv`, as in the cascade reader. Values are never logged at any
    level, and `DotenvLayer.__repr__` stays masked.

    When to use:
        - When you need exactly one named file rather than the directory cascade
        - In scripts, preflight checks, and test harnesses that must stay
          independent of ambient `DOTENV_*` / `ENV` configuration

    Args:
        path: The `.env` file to read — a `str` or `Path`, relative to the
            current working directory when not absolute. A directory raises
            `IsADirectoryError` (even with `missing_ok=True`); `""` and `"."`
            resolve to the cwd and therefore raise the same error.
        read_environ: Whether `os.environ` seeds the `${VAR}` interpolation
            base (default `False`). It is never merged into `values` and
            never mutated. With `interpolate=False` it has no effect.
        interpolate: Whether to run the `${VAR}` interpolation pass (default
            `True`). When `False`, `values` is the same dict as `raw_values`
            and holds the literal file text.
        missing_ok: When `True`, a missing file (including a missing parent
            directory and a broken symlink) logs `DEBUG` and returns an empty
            `DotenvLayer` (`files == ()`, `values is raw_values`) instead of
            raising. Only `FileNotFoundError` is suppressed: any other
            failure — a non-directory ancestor, an unreadable file, invalid
            UTF-8 — still propagates.

    Returns:
        A `DotenvLayer` with `base_dir == resolved_path.parent`, `files ==
        (resolved_path,)` when the file was read (even when empty), the
        interpolated (or literal) `values`, and the pre-interpolation
        `raw_values`.

    Raises:
        TypeError: If *read_environ*, *interpolate*, or *missing_ok* is not a
            `bool`. Validated before the path is stat-ed or opened.
        IsADirectoryError: If the resolved path is a directory, regardless of
            `missing_ok` (`.errno == errno.EISDIR`).
        FileNotFoundError: If the file does not exist and `missing_ok` is
            `False`, after logging the failure at `ERROR`.
        PermissionError: If the file exists but cannot be read — propagated
            even when `missing_ok=True`.
        NotADirectoryError: If a path component is not a directory —
            propagated even when `missing_ok=True`.
        UnicodeDecodeError: If the file is not valid UTF-8 — propagated even
            when `missing_ok=True`.

    Example:
        ```python
        from dotenvmodel import read_env_file

        layer = read_env_file("/etc/myapp/.env.production")
        layer.values["DATABASE_URL"]

        # Optional file: tolerate absence, fail on everything else
        layer = read_env_file("/etc/myapp/.env.local", missing_ok=True)

        # Keep every value exactly as written, never resolving ${VAR}
        layer = read_env_file(".env", interpolate=False)
        ```

    Note:
        This is a pure read, not an authorization check — do not treat a
        successful read as permission for the values' use. Reading a FIFO
        blocks until a writer closes it, exactly like any file open.

    See Also:
        - [`read_env_files`][dotenvmodel.loading.read_env_files]: The `.env`
          cascade reader this mirrors.
        - [`resolve_env_value`][dotenvmodel.loading.resolve_env_value]: Read
          one key from the layer, interpolated or as written.
    """
    _require_bool(read_environ, "read_environ")
    _require_bool(interpolate, "interpolate")
    _require_bool(missing_ok, "missing_ok")
    resolved_path = _absolutize_path(path)

    try:
        # Stat once before opening: fails missing files before INFO logging,
        # rejects directories regardless of `missing_ok`, and gives every
        # platform IsADirectoryError (opening a directory raises PermissionError
        # on Windows and IsADirectoryError on POSIX).
        st = resolved_path.stat()
        if stat.S_ISDIR(st.st_mode):
            logger.error(f"Environment file path is a directory: {resolved_path}")
            raise IsADirectoryError(
                errno.EISDIR, "Environment file path is a directory", str(resolved_path)
            )
        raw_values = _parse_dotenv_file(resolved_path)
    except FileNotFoundError:
        if not missing_ok:
            logger.error(f"Environment file not found: {resolved_path}")
            raise
        # `missing_ok` suppresses absence only; every other OSError above
        # keeps propagating. The shared empty layer keeps `values is
        # raw_values` true for the returned layer.
        logger.debug(f"Environment file not found (missing_ok=True): {resolved_path}")
        return _empty_layer(resolved_path.parent)

    values = _interpolated_view(raw_values, read_environ=read_environ, interpolate=interpolate)
    return DotenvLayer(
        values=values,
        base_dir=resolved_path.parent,
        files=(resolved_path,),
        raw_values=raw_values,
    )


def get_env_var(
    field_name: str, alias: str | Sequence[str] | None = None, prefix: str | None = None
) -> str | None:
    """Get environment variable value by field name or alias.

    Reads `os.environ` only — dotfile values are not consulted; use
    `read_env_files()` for the file layer. With several aliases, the first
    one present in the process environment wins (declaration order).

    When to use:
        - Use directly if you need to check a config env var without loading the full config

    Args:
        field_name: Name of the field (converted to UPPER_CASE for env var lookup)
        alias: Optional alias, or ordered aliases, that override the field name
            for env var lookup. When provided, `prefix` is NOT applied.
        prefix: Optional class-level prefix to prepend to the env var name.
            Not applied when an alias is provided.

    Returns:
        Environment variable value as string, or None if not set

    See Also:
        - [`get_env_var_names`][dotenvmodel.loading.get_env_var_names]: All names, in priority order.
    """
    for env_var_name in get_env_var_names(field_name, alias, prefix):
        value = os.getenv(env_var_name)
        if value is not None:
            return value
    return None


def get_env_var_names(
    field_name: str,
    alias: str | Sequence[str] | None = None,
    prefix: str | None = None,
) -> tuple[str, ...]:
    """Get every environment variable name a field reads, in priority order.

    An unaliased field resolves exactly one name: its upper-cased field name
    with `prefix` prepended. A field with one or more aliases resolves those
    aliases as written — absolute names, with no prefix — in declaration
    order. `get_env_var_name()` returns the first of them.

    When to use:
        - For generating documentation or .env.example files
        - For schema introspection that must recognise every name a field reads
        - For error messages that reference the env var name

    Args:
        field_name: Name of the field (converted to UPPER_CASE for env var lookup)
        alias: Optional alias, or ordered aliases, that override the field name.
            When provided, `prefix` is NOT applied.
        prefix: Optional class-level prefix to prepend. Not applied when an
            alias is provided.

    Returns:
        The environment variable names in priority order — never empty.

    Raises:
        TypeError: If `alias` is not a str, an ordered sequence of str, or None.
        ValueError: If an alias sequence is empty, or holds a blank or repeated
            name (see `normalize_aliases`).

    Example:
        ```python
        get_env_var_names("database_url")
        # ('DATABASE_URL',)
        get_env_var_names("host", prefix="DB_")
        # ('DB_HOST',)
        get_env_var_names("api_key", alias=["NEW_KEY", "OLD_KEY"])
        # ('NEW_KEY', 'OLD_KEY')
        ```

    See Also:
        - [`get_env_var`][dotenvmodel.loading.get_env_var]: Get the value, not just the names.
        - [`get_env_var_name`][dotenvmodel.loading.get_env_var_name]: The primary name only.
    """
    aliases = normalize_aliases(alias)
    if aliases:
        return aliases
    env_var_name = field_name.upper()
    if prefix:
        env_var_name = f"{prefix}{env_var_name}"
    return (env_var_name,)


def get_field_env_var_names(
    field_name: str, field_info: FieldInfo, prefix: str | None = None
) -> tuple[str, ...]:
    """Get every env var name a declared field reads, in priority order.

    The `FieldInfo` form of `get_env_var_names()`: it takes the field's ordered
    `aliases` snapshot as the source of truth, so the legacy scalar `alias`
    (whose `""` spelling is preserved for backward compatibility) cannot
    disagree with it. Prefer this over re-deriving the alias list at a call
    site whenever a `FieldInfo` is available.

    Args:
        field_name: Name of the field (converted to UPPER_CASE when unaliased).
        field_info: The field's declaration metadata.
        prefix: Optional class-level prefix, ignored when the field is aliased.

    Returns:
        The environment variable names in priority order — never empty.

    See Also:
        - [`get_env_var_names`][dotenvmodel.loading.get_env_var_names]: The
          `str`/sequence form.
    """
    return get_env_var_names(field_name, field_info.aliases or None, prefix)


def get_env_var_name(
    field_name: str, alias: str | Sequence[str] | None = None, prefix: str | None = None
) -> str:
    """Get the primary environment variable name for a field.

    When to use:
        - For generating documentation or .env.example files
        - For error messages that reference the primary env var name
        - Called internally during config loading

    Args:
        field_name: Name of the field (converted to UPPER_CASE for env var lookup)
        alias: Optional alias, or ordered aliases, that override the field name.
            When provided, `prefix` is NOT applied. For a multi-alias field the
            first declared alias is returned; use `get_env_var_names()` for
            the full list.
        prefix: Optional class-level prefix to prepend. Not applied when
            `alias` is provided.

    Returns:
        The primary environment variable name string.

    Example:
        ```python
        get_env_var_name("database_url")           # "DATABASE_URL"
        get_env_var_name("host", prefix="DB_")     # "DB_HOST"
        get_env_var_name("dsn", alias="DATABASE")  # "DATABASE" (no prefix)
        ```

    See Also:
        - [`get_env_var_names`][dotenvmodel.loading.get_env_var_names]: Every name, in priority order.
        - [`get_env_var`][dotenvmodel.loading.get_env_var]: Get the value, not just the name.
    """
    return get_env_var_names(field_name, alias, prefix)[0]
