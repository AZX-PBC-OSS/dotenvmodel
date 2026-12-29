"""Shared pytest fixtures, configuration, and assertions for dotenvmodel tests."""

import os
import re
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from dotenvmodel import DotEnvConfig, MultipleValidationErrors
from dotenvmodel.caching import _CACHED_ATTR
from dotenvmodel.loading import read_env_files
from dotenvmodel.types import BaseDsn

# Windows needs these few variables to start child processes: the interpreter
# loads system DLLs from SystemRoot and tempfile falls back to TEMP/TMP.
# Matching folds case, consistent with Windows environment lookup. POSIX keeps
# no ambient variables but still gets a deterministic HOME below so
# Path.home() never consults the host account database. Tests that launch bare
# executables later should supply an explicit environment.
_WINDOWS_ENV_ALLOWLIST = frozenset({"SYSTEMROOT", "TEMP", "TMP"})
_WINDOWS_ENV_ALLOWLIST_FOLDED = frozenset(name.casefold() for name in _WINDOWS_ENV_ALLOWLIST)

# Windows Path.home() needs USERPROFILE or HOMEDRIVE/HOMEPATH, and POSIX
# Path.home() needs HOME. Supply a deterministic home for each rather than
# trusting an ambient value.
_WINDOWS_TEST_HOME = r"C:\Users\dotenvmodel-tests"
_POSIX_TEST_HOME = "/home/dotenvmodel"


def _platform_environ(platform_name: str, environ: Mapping[str, str]) -> dict[str, str]:
    """Return the ambient entries the suite keeps at setup for *platform_name*."""
    if platform_name != "nt":
        return {}
    return {
        name: value
        for name, value in environ.items()
        if name.casefold() in _WINDOWS_ENV_ALLOWLIST_FOLDED
    }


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
    """Run every test against a cleared process environment.

    Any ambient variable can reach production code: field values, the load()
    knobs, ``${VAR}`` interpolation bases, unknown-key scans, and the log
    level all read ``os.environ``. A selective scrub list cannot keep up with
    hundreds of field names, so setup clears everything except the minimal
    Windows startup allowlist and supplies a deterministic home for path
    expansion on each platform. Tests that need a variable set it themselves.

    Teardown restores the exact pre-test snapshot in a finally block so a
    failing test or an interrupted generator cannot leak environment state
    into the next test.
    """
    yield from _snapshot_and_restore_environ()


def _snapshot_and_restore_environ() -> Generator[None, None, None]:
    """Generator that clears/restores ``os.environ`` around a test.

    This is the underlying logic for :func:`_isolate_environ`, extracted as
    a plain (non-fixture) generator so it can be driven manually in unit
    tests that verify the clear/restore behavior, the same pattern as
    ``_snapshot_and_restore_cached_state``.

    Drive with ``next(gen)`` to run setup (snapshot + clear), then
    ``next(gen)`` again to run teardown (restore); the second call raises
    ``StopIteration``.
    """
    before = dict(os.environ)
    os.environ.clear()
    os.environ.update(_platform_environ(os.name, before))
    if os.name == "nt":
        os.environ["USERPROFILE"] = _WINDOWS_TEST_HOME
    else:
        os.environ["HOME"] = _POSIX_TEST_HOME
    try:
        yield
    finally:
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
