"""Shared pytest fixtures, configuration, and assertions for dotenvmodel tests."""

import os
import re
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from dotenvmodel import DOTENV_KNOB_VARS, DotEnvConfig, MultipleValidationErrors
from dotenvmodel.caching import _CACHED_ATTR
from dotenvmodel.loading import read_env_files
from dotenvmodel.types import BaseDsn

# Environment variables that steer load() behavior (explicit argument >
# env var > default). Scrubbed at setup so an ambient value in the
# developer's or CI's shell cannot silently flip behavior for one test
# and not the next. The names come from the package's single source of
# truth, so a knob added to load() is scrubbed here automatically.
_KNOB_ENV_VARS = DOTENV_KNOB_VARS

# Env vars that tests use as field lookups but that distro profiles,
# containers, or developer shells commonly set. NAME is derived from the
# hostname by Debian/WSL profiles (verified: it broke the interpolation
# suite on such a machine by beating a field's default template), PORT and
# HOST come from container/PaaS conventions, and the rest are typical
# local-dev exports. An ambient value here silently overrides the dotfile
# value or default the test means to exercise, so they are scrubbed like
# the knobs above.
_AMBIENT_FIELD_ENV_VARS = (
    "API_KEY",
    "BASE_URL",
    "DATABASE_URL",
    "DEBUG",
    "ENVIRONMENT",
    "HOST",
    "LOG_LEVEL",
    "NAME",
    "PASSWORD",
    "PORT",
    "REDIS_URL",
    "TIMEOUT",
    "TOKEN",
    "WORKERS",
)

# Prefixes scanned against the ambient process environment by extra_policy and
# diagnostics tests. Scrubbed suite-wide so exported developer-shell variables
# under these prefixes cannot silently join an unknown-variable scan.
_AMBIENT_SCANNED_PREFIXES = (
    "APP_",
    "CACHE_",
    "CLOUD_",
    "DB_",
    "EMPTY_",
    "STRICT_",
    "WORKER_",
)
_AMBIENT_SCANNED_PREFIXES_FOLDED = tuple(prefix.casefold() for prefix in _AMBIENT_SCANNED_PREFIXES)


def _all_dotenv_subclasses() -> Iterator[type[DotEnvConfig]]:
    """Yield DotEnvConfig itself and every currently-alive subclass, recursively.

    The stack is seeded with the base class so its own cached state (if any)
    is snapshotted/restored too — the caching module stores instances as
    per-class ``__dict__`` entries, and the base class is itself a valid
    ``cached()`` target.

    ``type.__subclasses__()`` returns only direct subclasses and uses weak
    references internally — it does not prevent garbage collection of classes
    with no other referents (verified empirically). We walk the tree
    depth-first, deduplicating by identity to handle diamond hierarchies.
    """
    seen: set[type[DotEnvConfig]] = set()
    stack: list[type[DotEnvConfig]] = [DotEnvConfig]
    while stack:
        cls = stack.pop()
        if cls in seen:
            continue
        seen.add(cls)
        stack.extend(cls.__subclasses__())
        yield cls


@pytest.fixture(autouse=True)
def _isolate_environ() -> Iterator[None]:
    """Snapshot ``os.environ`` around every test and scrub ambient hazards.

    Two classes of ambient value are scrubbed at setup:

    - The load() behavior knobs (``ENV`` / ``DOTENV_*``): the documented
      channel is explicit argument > environment variable > default, so a
      stray knob in the ambient environment — a developer's shell, a CI
      runner, or a previous test that forgot to clean up — would silently
      flip precedence or file discovery for every test after it.
    - Field-name collisions (``_AMBIENT_FIELD_ENV_VARS``): a distro profile
      can export ``NAME`` (derived from the hostname), a container
      ``PORT``/``HOST``, a dev shell ``DEBUG``/``DATABASE_URL`` — any of
      which silently overrides the dotfile value or default a test means
      to exercise.

    Restoring the exact pre-test snapshot at teardown keeps any mid-test
    mutation (raw ``os.environ`` writes, subprocess helpers) from leaking
    onward. ``monkeypatch`` users are unaffected: its own undo runs against
    the same snapshot semantics, and this fixture never re-adds anything the
    test did not leave behind.
    """
    yield from _snapshot_and_restore_environ()


def _snapshot_and_restore_environ() -> Iterator[None]:
    """Generator that snapshots/restores ``os.environ`` around a test.

    This is the underlying logic for :func:`_isolate_environ`, extracted as
    a plain (non-fixture) generator so it can be driven manually in unit
    tests that verify the scrub/restore behavior — the same pattern as
    ``_snapshot_and_restore_cached_state``.

    Drive with ``next(gen)`` to run setup (snapshot + scrub), then
    ``next(gen)`` again to run teardown (restore); the second call raises
    ``StopIteration``.
    """
    before = dict(os.environ)
    for var in (*_KNOB_ENV_VARS, *_AMBIENT_FIELD_ENV_VARS):
        os.environ.pop(var, None)
    for name in list(os.environ):
        if name.casefold().startswith(_AMBIENT_SCANNED_PREFIXES_FOLDED):
            os.environ.pop(name, None)
    yield
    os.environ.clear()
    os.environ.update(before)


@pytest.fixture(autouse=True)
def _restore_cached_state() -> Iterator[None]:
    """Snapshot and restore ``_cached_entry`` on DotEnvConfig and every subclass.

    Function-scoped (autouse) because cached state must be restored after
    every single test — a session-scoped fixture would allow one test's
    cached instance to leak into the next.

    At setup, walks ``DotEnvConfig`` itself and every alive subclass and
    records which ones have their *own* ``_cached_entry`` entry in
    ``cls.__dict__`` (not inherited) and what the value is. At teardown,
    restores the exact pre-test state: classes that had an entry get it
    restored; classes discovered after the test that have an entry but did
    not have one before get it removed. Classes that had no entry before
    and still have none are untouched.

    This is a belt-and-suspenders safety net. For test files where every
    test defines its own locally-scoped subclass, isolation is already
    structural — the class goes out of scope when the test returns, and
    both the class and its cached instance become collectible together.
    This fixture protects against leaks from tests that use module-scoped
    or imported config classes and call ``cached()``.
    """
    yield from _snapshot_and_restore_cached_state()


def _snapshot_and_restore_cached_state() -> Iterator[None]:
    """Generator that snapshots/restores ``_cached_entry`` on the base class and all subclasses.

    This is the underlying logic for :func:`_restore_cached_state`, extracted
    as a plain (non-fixture) generator so it can also be driven manually in
    unit tests that verify the restore behavior — pytest 9+ disallows calling
    ``@pytest.fixture``-decorated functions directly.

    Drive with ``next(gen)`` to run setup (snapshot), then ``next(gen)``
    again to run teardown (restore); the second call raises ``StopIteration``.
    """
    before: dict[type, object] = {}
    for cls in _all_dotenv_subclasses():
        if _CACHED_ATTR in cls.__dict__:
            before[cls] = cls.__dict__[_CACHED_ATTR]

    yield

    for cls in _all_dotenv_subclasses():
        if cls in before:
            setattr(cls, _CACHED_ATTR, before[cls])
        elif _CACHED_ATTR in cls.__dict__:
            delattr(cls, _CACHED_ATTR)


def simulate_windows_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the key classifier see Windows' case-insensitive ``os.environ``.

    Windows stores the keys it is given in uppercase, so the schema module's
    platform check must be simulated for tests on this host. Patching
    ``os.name`` globally is not an option: ``pathlib`` consults it whenever a
    path is built, so the real load path would try to construct
    ``WindowsPath``. Only the module that reads the platform for environment
    classification is switched, and the real mapping stays in place so the
    classifier still reads the live process environment.
    """
    monkeypatch.setattr("dotenvmodel._schema.os", SimpleNamespace(name="nt", environ=os.environ))


def assert_secret_absent_from_chain(error: BaseException, *needles: str) -> None:
    """Assert no needle appears in ``error`` or anywhere along its exception chain.

    Shared by every redaction test rather than redefined per module: the
    attributes that can carry plaintext and the chain-walk rule are one
    contract, and a module whose private copy drifts silently stops detecting
    the leak it exists to catch.
    """
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        value = getattr(current, "value", "")
        notes = getattr(current, "__notes__", ())
        for needle in needles:
            assert needle not in str(current)
            assert needle not in repr(current)
            assert needle not in repr(value)
            # BaseDsn intentionally keeps str(dsn) raw for driver compatibility
            # while masking repr(dsn).
            if not isinstance(value, BaseDsn):
                assert needle not in str(value)
            assert needle not in str(getattr(current, "error_msg", ""))
            assert needle not in str(getattr(current, "constraint", ""))
            for note in notes:
                assert needle not in str(note)
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
        if isinstance(current, MultipleValidationErrors):
            pending.extend(current.errors)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)


# A generated value line, e.g. ``# TTL=PT30M`` or active ``API_KEY=``. Matches
# nothing else the dotenv renderer emits: description, ``# Type:``, and
# ``# Example:`` lines carry no uppercase environment variable directly followed
# by ``=``.
_GENERATED_VALUE_LINE = re.compile(r"^(?:# )?(?P<key>[A-Z][A-Z0-9_]*)=(?P<value>.*)$")


def generated_keys(example: str) -> set[str]:
    """Return the environment variable names published as value lines in *example*."""
    return {
        match["key"]
        for match in map(_GENERATED_VALUE_LINE.fullmatch, example.splitlines())
        if match is not None
    }


def generated_value(example: str, env_var: str) -> str:
    """Return the value the single generated line for *env_var* carries."""
    values = [
        match["value"]
        for match in map(_GENERATED_VALUE_LINE.fullmatch, example.splitlines())
        if match is not None and match["key"] == env_var
    ]
    assert len(values) == 1, f"expected one value line for {env_var} in:\n{example}"
    return values[0]


def write_generated_env_file(
    tmp_path: Path, example: str, *, skip_values: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Uncomment the generated value lines into a real `.env` and return its raw values.

    Reading the file back confirms the raw text supplied the value, not the
    field's own default of the same value. A value in *skip_values* stays
    commented: placeholder lines like the secret sentinel must not be
    uncommented into a loadable value.
    """
    lines = [
        f"{match['key']}={match['value']}"
        for match in map(_GENERATED_VALUE_LINE.fullmatch, example.splitlines())
        if match is not None and match["value"] not in skip_values
    ]
    assert lines, f"no value lines in:\n{example}"
    (tmp_path / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return read_env_files(env_dir=tmp_path, read_environ=False, load_local=False).values


@contextmanager
def forbid_path_filesystem_access() -> Generator[None]:
    """Make every filesystem-reaching `Path` method fail inside the block.

    Documentation rendering derives everything from the declaration, so a
    `Path` default is rendered, never resolved, probed, or stat-ed. Only the
    renders run inside the block; assertions stay outside it so a failure cannot
    make pytest's own traceback resolution call a stubbed method.
    """

    def unexpected_path_io(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("schema rendering must not access the filesystem")

    with pytest.MonkeyPatch.context() as no_path_io:
        for method in ("resolve", "exists", "is_file", "is_dir", "stat"):
            no_path_io.setattr(Path, method, unexpected_path_io)
        yield
