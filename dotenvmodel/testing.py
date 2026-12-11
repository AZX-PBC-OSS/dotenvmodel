"""Hermetic environment and cache isolation for tests.

A configuration test that reads the real process environment inherits whatever
the developer's shell, a CI runner, or a previous test left behind. This module
provides the one helper that makes such a test hermetic: `isolated_env()`
scrubs every environment variable the given config classes read, pins the
dotfile knobs, clears their cached instances, and restores the exact prior
environment and cache state on exit — including after an exception.

`DOTENV_KNOB_VARS` is the single source of truth for the six `load()` knob
variables, re-exported from the package root so a test that needs to scrub the
knobs by hand does not keep a drifting copy of their names.
"""

from __future__ import annotations

import os
from collections.abc import Generator, Mapping
from contextlib import contextmanager

from dotenvmodel._constants import (
    DOTENV_KNOB_VARS,
    DOTENV_LOAD_LOCAL,
    DOTENV_READ_DOTFILES,
)
from dotenvmodel._schema import iter_section_classes
from dotenvmodel.caching import begin_isolation, end_isolation
from dotenvmodel.config import DotEnvConfig


@contextmanager
def isolated_env(
    *config_classes: type[DotEnvConfig],
    read_dotfiles: bool = False,
    reset_caches: bool = True,
    env: Mapping[str, str] | None = None,
) -> Generator[None, None, None]:
    """Run a block against a scrubbed process environment and cold caches.

    When to use:
        - A test exercises the real `load()` cascade (dotfiles, the process
          environment, environment selection) and must not inherit ambient
          variables, an ambient `ENV`, or a previously cached singleton.
        - A test needs `.env` reading without `.env.local` bleeding into it.
        - A fixture must guarantee that a failure inside the block still
          restores the environment and caches for the tests that follow.

    Args:
        config_classes: The concrete `DotEnvConfig` subclasses the block loads.
            Each contributes its recursive env-var names, its root
            `env_selector_var`, and its recursive `env_prefix` values to the
            scrub list, and — with *reset_caches* — every class in its tree
            (see `iter_section_classes`) has its cached instance cleared. Pass
            none to scrub only the knob variables (`DOTENV_KNOB_VARS`).
        read_dotfiles: Whether `.env` files may be read inside the block
            (default `False`). Independent of this flag, `DOTENV_LOAD_LOCAL`
            is pinned to `"false"` before *env* is applied, suppressing
            `.env.local` and `.env.{env}.local` unless *env* overrides
            `DOTENV_LOAD_LOCAL`.
        reset_caches: Whether to clear the cached instances of every section
            class in *config_classes* (default `True`), so `cached()` inside
            the block loads afresh. With `False`, caches are left exactly as
            they are and no cache state is snapshotted.
        env: Values to install in `os.environ` inside the block, applied last
            so they win over both the scrub and the default
            `DOTENV_LOAD_LOCAL` / `DOTENV_READ_DOTFILES` pins (for example,
            `env={"DOTENV_LOAD_LOCAL": "true"}` re-enables local dotfiles).
            Use this instead of `monkeypatch` when the values must also be
            visible to a nested load with `read_environ=True`. Pass only the
            explicit overrides the test needs: passing `os.environ` or a copy
            of the ambient environment reinstates scrubbed variables and knobs.

    Raises:
        TypeError: Before any state is mutated, if *read_dotfiles* or
            *reset_caches* is not a `bool`, if a *config_classes* entry is not
            a concrete `DotEnvConfig` subclass, or if *env* is not a mapping of
            `str` to `str`. Messages never include a supplied environment value.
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
        name and root `env_selector_var` of *config_classes*, and every
        variable whose name starts with any recursive `env_prefix` of
        *config_classes* (including variables no field declares). A `${VAR}`
        reference to a variable outside that scrub set still resolves against
        whatever remains in `os.environ`; pass those names through *env* when
        they must be fixed too.

    Example:
        ```python
        from dotenvmodel import DotEnvConfig, Field
        from dotenvmodel.testing import isolated_env


        class Settings(DotEnvConfig):
            env_prefix = "APP_"
            host: str = Field(default="localhost")


        def test_reads_the_local_dotfile() -> None:
            with isolated_env(Settings, env={"APP_HOST": "db.internal"}):
                assert Settings.load(read_dotfiles=False).host == "db.internal"
            # The ambient environment and any cached() instance are back.
        ```
    """
    if not isinstance(read_dotfiles, bool):
        raise TypeError(f"read_dotfiles must be a bool, got {type(read_dotfiles).__name__}")
    if not isinstance(reset_caches, bool):
        raise TypeError(f"reset_caches must be a bool, got {type(reset_caches).__name__}")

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
        if root.env_selector_var:
            # Only root selectors: a nested section's selector is inert until
            # that section is loaded on its own, which its test does by passing
            # it here as a root.
            scrub_names.add(root.env_selector_var)
        scrub_prefixes |= root.env_prefixes(recursive=True)

    before_env = dict(os.environ)
    cached_entries = begin_isolation(section_classes) if reset_caches else ()
    try:
        _scrub_environ(scrub_names, tuple(scrub_prefixes))
        os.environ[DOTENV_LOAD_LOCAL] = "false"
        os.environ[DOTENV_READ_DOTFILES] = "true" if read_dotfiles else "false"
        if env is not None:
            os.environ.update(env)
        yield
    finally:
        _restore_environ(before_env)
        if reset_caches:
            end_isolation(cached_entries)


def _scrub_environ(names: set[str], prefixes: tuple[str, ...]) -> None:
    """Remove every variable named in *names* or starting with one of *prefixes*."""
    if os.name == "nt":
        # Windows stores os.environ keys in uppercase and looks them up
        # case-insensitively; mixed-case aliases and prefixes must match that.
        names = {name.upper() for name in names}
        prefixes = tuple(prefix.upper() for prefix in prefixes)
    for name in list(os.environ):
        if name in names or name.startswith(prefixes):
            del os.environ[name]


def _restore_environ(before: Mapping[str, str]) -> None:
    """Return ``os.environ`` to exactly *before*, touching only what changed."""
    for name in list(os.environ):
        if name not in before:
            del os.environ[name]
    for name, value in before.items():
        if os.environ.get(name) != value:
            os.environ[name] = value
