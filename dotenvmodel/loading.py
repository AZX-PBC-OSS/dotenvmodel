"""Environment variable and .env file reading, plus load-parameter resolution."""

import io
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

from dotenvmodel._constants import LOGGER_NAME

# Module-level logger
logger = logging.getLogger(LOGGER_NAME)

_TRUTHY = frozenset(("true", "1", "yes", "on"))
_FALSY = frozenset(("false", "0", "no", "off"))


@dataclass(frozen=True, kw_only=True)
class LoadParams:
    """Resolved load settings for one `load()` / `reload()` / `cached()` call.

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
    """The merged `.env` cascade for one load — read, never injected.

    Attributes:
        values: Merged key/value pairs; a later (more specific) file wins,
            and bare keys (`KEY` with no `=`) are left unset — python-dotenv's
            `load_dotenv()` skips them too, so a bare key never satisfies a
            field with `""`. Each value is interpolated unless the reader was
            called with `interpolate=False`.
        base_dir: The directory the cascade was read from.
        files: The files that existed and were read, in cascade order.
        raw_values: The same keys holding the merged text *before* the
            `${VAR}` interpolation pass, so a field that opted out of
            interpolation can take the text exactly as the files wrote it
            while its siblings see `values`. Excluded from equality and
            hashing (`compare=False`); with `interpolate=False` it is the
            same dict as `values`. A non-empty snapshot is used exclusively
            for raw lookups; an empty one means none was captured (e.g. a
            hand-built layer omitting it), so `values` serves as the literal
            view.

    Note:
        `repr()` is masked by design: it shows key names and counts, never
        values — merged values may be secrets, including process-env values
        pulled in via `${VAR}` interpolation. Access `values` directly when
        you need them.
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
        env = selected or os.getenv("ENV") or "dev"

    if not env or not all(c.isalnum() or c in ("-", "_") for c in env):
        raise ValueError(
            f"Invalid environment name: {env!r}. "
            "Environment names must only contain alphanumeric characters, hyphens, and underscores."
        )
    return env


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
    if isinstance(env_dir, str):
        env_dir = Path(env_dir)
    if env_dir is not None:
        return env_dir if env_dir.is_absolute() else Path.cwd() / env_dir
    env_dir_str = os.getenv("DOTENV_DIR")
    if env_dir_str:
        from_env_var = Path(env_dir_str)
        return from_env_var if from_env_var.is_absolute() else Path.cwd() / from_env_var
    return Path.cwd()


def resolve_bool(value: bool | None, env_var: str, default: bool) -> bool:
    """Resolve a boolean knob: explicit argument > env var > default.

    When to use:
        - Called by `resolve_load_params()` for every boolean parameter

    Args:
        value: Explicit argument; anything but None wins immediately.
        env_var: Environment variable consulted when `value` is None.
        default: Value used when the env var is unset — or unparseable.

    Returns:
        The resolved boolean.

    Note:
        A stray env var never raises: values are stripped, then parsed
        case-insensitively against `true/1/yes/on` and `false/0/no/off`.
        A whitespace-only value is treated as unset (returning `default`
        silently — the same policy `DOTENV_DIR` applies to an empty value);
        anything else logs a warning naming the variable and value, then
        falls back to `default`.
    """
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
        f"Invalid boolean value {raw!r} for {env_var}; expected one of "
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
        ValueError: If the resolved environment name is invalid (see
            `resolve_env_name`).

    See Also:
        - [`DotEnvConfig.load`][dotenvmodel.config.DotEnvConfig.load]: Consumes these params.
        - [`LoadParams`][dotenvmodel.loading.LoadParams]: The record type.
    """
    resolved_env = resolve_env_name(env, env_selector_var=env_selector_var)
    return LoadParams(
        env=resolved_env,
        override=resolve_bool(override, "DOTENV_OVERRIDE", default=False),
        env_dir=resolve_env_dir(env_dir),
        read_dotfiles=resolve_bool(read_dotfiles, "DOTENV_READ_DOTFILES", default=True),
        read_environ=resolve_bool(read_environ, "DOTENV_READ_ENVIRON", default=True),
        load_local=resolve_bool(
            load_local, "DOTENV_LOAD_LOCAL", default=resolved_env.lower() != "test"
        ),
    )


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

    The single precedence rule every `DotEnvConfig` field lookup uses, exposed
    for callers that need the same answer outside a load. Pure and
    side-effect-free: it reads `os.environ` (or the supplied mapping) and the
    already-merged layer, never the filesystem, and logs the winning source
    only — never the value, which may be a secret.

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
            an empty snapshot means none was captured (e.g. a hand-built layer
            omitting it), so `values` is the literal view.

    Returns:
        The winning raw value, or None when no layer has the variable.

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
        - [`LoadParams`][dotenvmodel.loading.LoadParams]: The resolved knobs.
    """
    effective_override = (
        override if override is not None else (params.override if params is not None else False)
    )
    effective_read_environ = (
        read_environ
        if read_environ is not None
        else (params.read_environ if params is not None else True)
    )

    environ_value = None
    if effective_read_environ:
        environ_value = (os.environ if environ is None else environ).get(env_var_name)
    # A reader-produced layer always carries a raw snapshot; a hand-built one
    # may omit it, in which case `values` is the best available literal view.
    file_value = (
        (
            dotenv_layer.values if interpolate else dotenv_layer.raw_values or dotenv_layer.values
        ).get(env_var_name)
        if dotenv_layer is not None
        else None
    )

    if effective_override:
        value, source = (
            (file_value, "dotfile layer")
            if file_value is not None
            else (environ_value, "process env")
        )
    else:
        value, source = (
            (environ_value, "process env")
            if environ_value is not None
            else (file_value, "dotfile layer")
        )

    # Log the source only, never the value — a raw value may be a secret.
    if value is not None:
        logger.debug(f"{env_var_name}: resolved from {source}")
    else:
        logger.debug(f"{env_var_name}: unset in every layer")
    return value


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


def read_env_files(
    env: str | None = None,
    *,
    env_dir: Path | str | None = None,
    load_local: bool | None = None,
    read_environ: bool | None = None,
    interpolate: bool = True,
) -> DotenvLayer:
    """Read the cascading .env files and merge them — purely, without touching os.environ.

    The process environment is never written; the merged values are
    returned instead. Files are probed in Node.js-style cascade order and merged
    with later (more specific) files winning, regardless of any override
    policy — the override policy is applied later, once, against the whole
    merged layer (see `DotEnvConfig.load()`).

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
    interpolate also receives the file text as written — the reader never
    records the reference base, so nothing can re-interpolate later.

    Probing order:
        1. `.env` (base configuration)
        2. `.env.local` (local base overrides — only when `load_local`)
        3. `.env.{env}` (environment-specific)
        4. `.env.{env}.local` (local environment overrides — only when `load_local`)

    When to use:
        - Called automatically by `DotEnvConfig.load()` — you rarely call this directly
        - Call directly if you need the merged dotfile layer without creating a config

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
        interpolate: Whether to run the `${VAR}` interpolation pass over the
            merged layer at all (default `True`). When False, `values` holds
            the merged text exactly as the files wrote it; `raw_values`
            always does, and `read_environ` has no effect — there is no
            pass left for it to seed. This is a whole-cascade switch for
            direct callers; per-field opt-outs read `raw_values` instead
            (see `resolve_env_value`)

    Returns:
        A `DotenvLayer` with the merged values, the base directory, the
        files that were read, and the pre-interpolation merged text

    Raises:
        ValueError: If `env` contains invalid characters (only alphanumeric,
            hyphens, and underscores allowed — prevents path traversal)
        FileNotFoundError: If the resolved base directory doesn't exist
        NotADirectoryError: If the resolved base directory exists but is not
            a directory — typically `DOTENV_DIR` or `env_dir` pointed at a
            `.env` file itself rather than the directory containing it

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
        ```

    See Also:
        - [`DotEnvConfig.load`][dotenvmodel.config.DotEnvConfig.load]: Loads config, applying its override policy against this layer.
        - [`resolve_env_value`][dotenvmodel.loading.resolve_env_value]: Read one key from a layer, interpolated or as written.
        - [`get_env_var`][dotenvmodel.loading.get_env_var]: Get a single env var by field name.
    """
    resolved_env = resolve_env_name(env)
    logger.info(f"Loading configuration for environment: {resolved_env}")

    base_dir = resolve_env_dir(env_dir)
    logger.debug(f"Base directory for .env files: {base_dir}")

    # is_dir(), not exists(): a regular file passes an existence check but
    # yields an empty cascade and a "No .env files found" warning that names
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
        load_local, "DOTENV_LOAD_LOCAL", default=resolved_env.lower() != "test"
    )

    # Same tier resolution as load(): explicit argument > DOTENV_READ_ENVIRON
    # > default True. This knob — and every other DOTENV_* knob above —
    # still resolves from os.environ even when it resolves to False; the
    # False value excludes os.environ as a VALUE source (the interpolation
    # base below) only.
    resolved_read_environ = resolve_bool(read_environ, "DOTENV_READ_ENVIRON", default=True)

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
        if file_path.exists():
            logger.info(f"Reading .env file: {file_path}")
            file_values: dict[str, str | None]
            if file_path.is_file() or file_path.is_fifo():
                content = file_path.read_text(encoding="utf-8")
                # dotenv_values() is pure (no os.environ writes). Reading with
                # interpolate=False defers ${VAR} resolution to one pass over
                # the whole merged layer below, so a later file's references
                # can see an earlier file's values without any injection.
                # Parsing and duplicate scanning share this single snapshot so
                # FIFOs are not opened twice and concurrent writes cannot make
                # warnings disagree with merged values.
                file_values = dotenv_values(stream=io.StringIO(content), interpolate=False)
                _warn_on_duplicate_keys(file_path, content)
            else:
                file_values = {}
            # A bare key (`KEY` with no `=`) comes back as None and is
            # dropped, matching load_dotenv(), which never sets such keys.
            values.update({k: v for k, v in file_values.items() if v is not None})
            loaded_files.append(file_path)
        else:
            logger.debug(f"{file_path} not found (skipping)")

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
    if interpolate:
        values = _interpolate(raw_values, environ=os.environ if resolved_read_environ else {})

    if loaded_files:
        logger.info(
            f"Successfully loaded {len(loaded_files)} file(s): "
            f"{', '.join(str(f) for f in loaded_files)}"
        )
    else:
        logger.warning(f"No .env files found in {base_dir}")

    return DotenvLayer(
        values=values, base_dir=base_dir, files=tuple(loaded_files), raw_values=raw_values
    )


def get_env_var(field_name: str, alias: str | None = None, prefix: str | None = None) -> str | None:
    """Get environment variable value by field name or alias.

    Reads `os.environ` only — dotfile values are not consulted; use
    `read_env_files()` for the file layer.

    When to use:
        - Use directly if you need to check a config env var without loading the full config

    Args:
        field_name: Name of the field (converted to UPPER_CASE for env var lookup)
        alias: Optional alias that overrides the field name for env var lookup.
            When provided, `prefix` is NOT applied.
        prefix: Optional class-level prefix to prepend to the env var name.
            Not applied when `alias` is provided.

    Returns:
        Environment variable value as string, or None if not set

    See Also:
        - [`get_env_var_name`][dotenvmodel.loading.get_env_var_name]: Get just the name, not the value.
    """
    # Use alias if provided, otherwise convert field_name to UPPER_CASE
    env_var_name = alias if alias else field_name.upper()

    # Prepend prefix if provided (and alias is not used, since alias is absolute)
    if prefix and not alias:
        env_var_name = f"{prefix}{env_var_name}"

    return os.getenv(env_var_name)


def get_env_var_name(field_name: str, alias: str | None = None, prefix: str | None = None) -> str:
    """Get the environment variable name for a field.

    When to use:
        - For generating documentation or .env.example files
        - For error messages that reference the env var name
        - Called internally during config loading

    Args:
        field_name: Name of the field (converted to UPPER_CASE for env var lookup)
        alias: Optional alias that overrides the field name. When provided,
            `prefix` is NOT applied.
        prefix: Optional class-level prefix to prepend. Not applied when
            `alias` is provided.

    Returns:
        The environment variable name string

    Example:
        ```python
        get_env_var_name("database_url")           # "DATABASE_URL"
        get_env_var_name("host", prefix="DB_")     # "DB_HOST"
        get_env_var_name("dsn", alias="DATABASE")  # "DATABASE" (no prefix)
        ```

    See Also:
        - [`get_env_var`][dotenvmodel.loading.get_env_var]: Get the value, not just the name.
    """
    # Use alias if provided, otherwise convert field_name to UPPER_CASE
    env_var_name = alias if alias else field_name.upper()

    # Prepend prefix if provided (and alias is not used, since alias is absolute)
    if prefix and not alias:
        env_var_name = f"{prefix}{env_var_name}"

    return env_var_name
