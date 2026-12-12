"""Hermetic environment and cache isolation for tests.

A configuration test that reads the real process environment inherits whatever
the developer's shell, a CI runner, or a previous test left behind. This module
provides the one helper that makes such a test hermetic: `isolated_env()`
scrubs every environment variable the given config classes read, sets the
dotfile knobs for the block, clears their cached instances, and restores the
exact prior environment and cache state on exit — including after an exception.

`DOTENV_KNOB_VARS` is the single source of truth for the six `load()` knob
variables, re-exported from the package root so a test that needs to scrub the
knobs by hand does not keep a drifting copy of their names.
"""

from __future__ import annotations

import os
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path

from dotenvmodel._constants import (
    DOTENV_DIR,
    DOTENV_KNOB_VARS,
    DOTENV_LOAD_LOCAL,
    DOTENV_READ_DOTFILES,
)
from dotenvmodel._schema import iter_section_classes
from dotenvmodel.caching import begin_isolation, end_isolation
from dotenvmodel.config import DotEnvConfig

# Declaring the re-export here is what makes it public: without __all__, a
# strict external type checker reports DOTENV_KNOB_VARS as a private import
# of dotenvmodel._constants.
__all__ = ["DOTENV_KNOB_VARS", "isolated_env"]


@contextmanager
def isolated_env(
    *config_classes: type[DotEnvConfig],
    read_dotfiles: bool = False,
    load_local: bool | None = False,
    env_dir: Path | str | None = None,
    reset_caches: bool = True,
    env: Mapping[str, str] | None = None,
) -> Generator[None, None, None]:
    """Run a block against a scrubbed process environment and cold caches.

    When to use:
        - A test exercises the real `load()` cascade (dotfiles, the process
          environment, environment selection) and must not inherit ambient
          variables, an ambient `ENV`, or a previously cached singleton.
        - A test needs `.env` reading without `.env.local` bleeding into it.
        - A test exercises `.env.local` precedence, or fixtures its `.env`
          files in a directory other than the cwd, without spelling the
          `DOTENV_LOAD_LOCAL` / `DOTENV_DIR` variables by hand.
        - A fixture must guarantee that a failure inside the block still
          restores the environment and caches for the tests that follow.

    Args:
        config_classes: The concrete `DotEnvConfig` subclasses the block loads.
            Each contributes its recursive env-var names, every
            `env_selector_var` in the passed config trees, and its recursive
            `env_prefix` values to the scrub list, and — with *reset_caches* —
            every class in its tree (see `iter_section_classes`) has its cached
            instance cleared. Pass none to scrub only the knob variables
            (`DOTENV_KNOB_VARS`).
        read_dotfiles: Whether `.env` files may be read inside the block
            (default `False`). `False` pins `DOTENV_READ_DOTFILES="false"`;
            `True` leaves `DOTENV_READ_DOTFILES` absent so `load()` applies
            its own default (`True`).
        load_local: Whether `.env.local` and `.env.{env}.local` are included
            inside the block when dotfile reading is enabled. `False` (the
            default) pins `DOTENV_LOAD_LOCAL="false"`; `True` pins `"true"`;
            `None` leaves `DOTENV_LOAD_LOCAL` absent so `load()` applies its
            own default (skipped when the resolved environment is `"test"`,
            otherwise enabled). This setting only takes effect when dotfile
            reading is enabled (`read_dotfiles=True`, or when a caller passes
            `read_dotfiles=True` to `load()`).
        env_dir: Base directory for `.env` discovery inside the block.
            Assigns `DOTENV_DIR` for the duration of the block (an explicit
            `load(env_dir=...)` still overrides it), independent of
            *read_dotfiles* — setting a directory never enables dotfile
            reading. A `str` is installed verbatim, so `env_dir=""` sets an
            empty `DOTENV_DIR`, which a load treats like an unset one and
            resolves to the cwd; `None` leaves `DOTENV_DIR` absent.
        reset_caches: Whether to clear the cached instances of every section
            class in *config_classes* (default `True`), so `cached()` inside
            the block loads afresh. With `False`, caches are left exactly as
            they are and no cache state is snapshotted.
        env: Values to install in `os.environ` inside the block, applied last
            so they win over the scrub, the *read_dotfiles* / *load_local* /
            *env_dir* pins, and `DOTENV_DIR` (for example,
            `env={"DOTENV_LOAD_LOCAL": "true"}` re-enables local dotfiles).
            Use this instead of `monkeypatch` when the values must also be
            visible to a nested load with `read_environ=True`. Pass only the
            explicit overrides the test needs: passing `os.environ` or a copy
            of the ambient environment reinstates scrubbed variables and knobs.

    Raises:
        TypeError: Before any state is mutated, if *read_dotfiles* or
            *reset_caches* is not a `bool`, if *load_local* is neither a
            `bool` nor `None`, if *env_dir* is neither a `Path`, a `str`, nor
            `None`, if a *config_classes* entry is not a concrete
            `DotEnvConfig` subclass, or if *env* is not a mapping of `str` to
            `str`. Messages name the offending type, never the supplied value.
        RuntimeError: If entered from within any selected class's own in-flight
            cached load. Rejection happens before the environment or caches change.
        ValueError: If a config tree contains a cyclic nested section, or the
            process environment rejects one of the values being installed
            (both leave the environment and caches untouched, or fully
            restored, when raised from inside the block).

    Note:
        The block mutates the process-global `os.environ`, so it is not safe
        to enter from two threads or two tests at once. Keep it in the test
        that owns the values it sets.

        Restoration is differential: keys added inside the block are removed,
        and changed or deleted keys are restored to their exact pre-entry
        values, so an enclosing fixture's environment survives nested blocks.
        Cache restoration re-installs the exact pre-entry instances and drops
        any instance populated inside the block.

        Scrubbing removes the six knob variables, every declared field/alias
        name and every `env_selector_var` in the passed config trees, and every
        variable whose name starts with any recursive `env_prefix` of
        *config_classes* (including variables no field declares). Prefixes
        match case-insensitively, the way the unknown-key scan reads them, so
        `app_port` is scrubbed by an `APP_` config too. Exact names match
        case-insensitively only on Windows, where the process environment is
        case-insensitive too. A `${VAR}`
        reference to a variable outside that scrub set still resolves against
        whatever remains in `os.environ`; pass those names through *env* when
        they must be fixed too.

    Example:
        ```python
        from pathlib import Path

        from dotenvmodel import DotEnvConfig, Field
        from dotenvmodel.testing import isolated_env


        class Settings(DotEnvConfig):
            env_prefix = "APP_"
            host: str = Field(default="localhost")


        def test_local_dotfiles_beat_the_base_file(tmp_path: Path) -> None:
            (tmp_path / ".env").write_text("APP_HOST=file.internal\n")
            (tmp_path / ".env.local").write_text("APP_HOST=local.internal\n")

            with isolated_env(Settings, read_dotfiles=True, env_dir=tmp_path):
                assert Settings.load().host == "file.internal"

            with isolated_env(Settings, read_dotfiles=True, load_local=True, env_dir=tmp_path):
                assert Settings.load().host == "local.internal"
            # The ambient environment and any cached() instance are back.
        ```
    """
    if not isinstance(read_dotfiles, bool):
        raise TypeError(f"read_dotfiles must be a bool, got {type(read_dotfiles).__name__}")
    if load_local is not None and not isinstance(load_local, bool):
        raise TypeError(f"load_local must be a bool or None, got {type(load_local).__name__}")
    if env_dir is not None and not isinstance(env_dir, (Path, str)):
        # Type name only: a rejected path-like may carry a value in its repr.
        raise TypeError(f"env_dir must be a Path, str, or None, got {type(env_dir).__name__}")
    if not isinstance(reset_caches, bool):
        raise TypeError(f"reset_caches must be a bool, got {type(reset_caches).__name__}")

    # Stringify once, before the first mutation: an empty string reaches
    # DOTENV_DIR verbatim, where resolve_env_dir() treats it like a missing
    # value and falls back to the cwd.
    env_dir_str = None if env_dir is None else str(env_dir)

    roots = tuple(dict.fromkeys(config_classes))
    for config_cls in roots:
        if not isinstance(config_cls, type) or not issubclass(config_cls, DotEnvConfig):
            # Type name only: a mistyped entry may be an instance holding values.
            raise TypeError(
                "isolated_env() arguments must be DotEnvConfig subclasses, got "
                f"{type(config_cls).__name__}"
            )
        if config_cls is DotEnvConfig:
            raise TypeError(
                "isolated_env() arguments must be concrete DotEnvConfig subclasses, "
                "not DotEnvConfig itself, which declares no fields"
            )

    if env is not None:
        if not isinstance(env, Mapping):
            # No repr: the caller may have handed over real values.
            raise TypeError(f"env must be a Mapping[str, str] or None, got {type(env).__name__}")
        # A live mapping such as os.environ must be copied before the scrub
        # mutates it; otherwise its caller-supplied overrides disappear.
        env = dict(env)
        for name, value in env.items():
            if not isinstance(name, str):
                raise TypeError(f"env keys must be str, got {type(name).__name__}")
            if not isinstance(value, str):
                raise TypeError(
                    f"env values must be str, got {type(value).__name__} for key {name!r}"
                )

    # Every schema read happens before the first mutation, so a cyclic tree
    # (ValueError) or an unresolvable type alias stops the block with the
    # process environment and every cache untouched.
    section_classes = tuple(
        dict.fromkeys(cls for root in roots for cls in iter_section_classes(root))
    )
    scrub_names = set(DOTENV_KNOB_VARS)
    scrub_prefixes: set[str] = set()
    for root in roots:
        scrub_names |= root.env_var_names(recursive=True)
        scrub_prefixes |= root.env_prefixes(recursive=True)
    for cls in section_classes:
        if cls.env_selector_var:
            scrub_names.add(cls.env_selector_var)

    before_env = dict(os.environ)
    cached_entries = begin_isolation(section_classes) if reset_caches else ()
    try:
        _scrub_environ(scrub_names, tuple(scrub_prefixes))
        if not read_dotfiles:
            os.environ[DOTENV_READ_DOTFILES] = "false"
        if load_local is not None:
            os.environ[DOTENV_LOAD_LOCAL] = "true" if load_local else "false"
        if env_dir_str is not None:
            os.environ[DOTENV_DIR] = env_dir_str
        if env is not None:
            os.environ.update(env)
        yield
    finally:
        _restore_environ(before_env)
        if reset_caches:
            end_isolation(cached_entries)


def _scrub_environ(names: set[str], prefixes: tuple[str, ...]) -> None:
    """Remove every variable named in *names* or starting with one of *prefixes*.

    Prefix matching folds case on every platform because the unknown-key scan
    folds candidate scope: leaving an ambient `app_port` behind an `APP_`
    config would let a strict policy or diagnostics scan report it inside a
    block that promises to be hermetic. Exact names follow the platform instead:
    Windows stores environment keys in uppercase, while POSIX treats a
    case-variant absolute alias as a distinct, potentially unrelated variable.
    """
    if os.name == "nt":
        names = {name.upper() for name in names}
    folded_prefixes = tuple(prefix.casefold() for prefix in prefixes)
    for name in list(os.environ):
        if name in names or name.casefold().startswith(folded_prefixes):
            del os.environ[name]


def _restore_environ(before: Mapping[str, str]) -> None:
    """Return ``os.environ`` to exactly *before*, touching only what changed."""
    for name in list(os.environ):
        if name not in before:
            del os.environ[name]
    for name, value in before.items():
        if os.environ.get(name) != value:
            os.environ[name] = value
