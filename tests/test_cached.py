"""Tests for the cached() / reset_cached() singleton accessor on DotEnvConfig."""

import contextlib
import os
import subprocess
import sys
import textwrap
import threading
import typing
from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar, assert_type

import pytest

import dotenvmodel.caching
from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    LoadParams,
    MissingFieldError,
    Required,
    ValidationError,
    ValidatorContext,
)
from dotenvmodel.caching import _CacheEntry, has_cached
from tests.conftest import assert_secret_absent_from_chain

# A project-wide autouse fixture in tests/conftest.py snapshots and restores
# _cached_entry on every alive DotEnvConfig subclass after each test.
# For THIS file, the fixture is belt-and-suspenders: every test defines its
# own locally-scoped subclass, so when the test function returns, the class
# object becomes unreachable and both the class and its cached instance are
# collectible — isolation is a structural property, not something a fixture
# provides. The conftest fixture protects other test files that use
# module-scoped or imported config classes and call cached().


class _FakeMonotonicClock:
    """A hand-driven ``time.monotonic`` double: tests advance time, never sleep."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _FakeMonotonicClock:
    """Drive TTL expiry through the caching module's monotonic clock seam."""
    fake = _FakeMonotonicClock()
    monkeypatch.setattr(dotenvmodel.caching, "_monotonic", fake)
    return fake


class TestCached:
    """Test cached() singleton accessor and reset_cached()."""

    def test_repeated_calls_return_same_instance(self, monkeypatch) -> None:
        """Repeated cached() calls return the exact same instance."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "first")

        first = Config.cached()
        second = Config.cached()

        assert first is second

    def test_cold_cache_loads_an_unprefixed_dotenv_scoped_config(self, monkeypatch) -> None:
        """A dotenv-only scope lets an unprefixed config be cache-loaded."""

        class Config(DotEnvConfig):
            extra_policy = "forbid"
            extra_policy_scope = "dotenv"
            port: int = Field(default=8000)

        monkeypatch.setenv("PORT_TYPO", "1")

        config = Config.cached(read_dotfiles=False)

        assert config.port == 8000
        assert Config.cached() is config

    def test_env_read_only_once(self, monkeypatch) -> None:
        """cached() does not re-read the environment after the first call."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "original")

        first = Config.cached()
        assert first.value == "original"

        # Mutate the environment — cached should NOT pick this up.
        monkeypatch.setenv("VALUE", "changed")

        second = Config.cached()
        assert second is first
        assert second.value == "original"

    def test_load_called_exactly_once_across_repeated_calls(self, monkeypatch) -> None:
        """cached() calls the underlying load() exactly once across repeated calls."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "first")

        load_count = 0
        original_load = Config.load

        def counting_load(*args, **kwargs):
            nonlocal load_count
            load_count += 1
            return original_load(*args, **kwargs)

        monkeypatch.setattr(Config, "load", counting_load)

        for _ in range(4):
            Config.cached()

        assert load_count == 1

    def test_reset_cached_picks_up_changed_env(self, monkeypatch) -> None:
        """reset_cached() forces the next cached() call to re-read env."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "first")
        first = Config.cached()
        assert first.value == "first"

        monkeypatch.setenv("VALUE", "second")
        Config.reset_cached()
        second = Config.cached()
        assert second.value == "second"
        assert second is not first

    def test_reset_cached_safe_when_nothing_cached(self) -> None:
        """reset_cached() is a no-op when nothing is cached yet."""

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        assert not has_cached(Config)
        Config.reset_cached()

        assert not has_cached(Config)
        loaded = Config.cached()
        assert loaded.value == "x"
        assert has_cached(Config)

    def test_read_environ_false_cold_path_loads_from_dotfiles_not_the_process_env(
        self, tmp_path, monkeypatch
    ) -> None:
        """cached(read_environ=False) on a cold cache: the file value beats a set env var."""

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        (tmp_path / ".env").write_text("VALUE=from_file\n")
        monkeypatch.setenv("VALUE", "from_env")

        config = Config.cached(env_dir=tmp_path, read_environ=False)

        assert config.value == "from_file"

    def test_independent_subclasses_have_independent_caches(self, monkeypatch) -> None:
        """Two different DotEnvConfig subclasses cache independently."""

        class ConfigA(DotEnvConfig):
            value: str = Field()

        class ConfigB(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "from_a")
        a = ConfigA.cached()

        monkeypatch.setenv("VALUE", "from_b")
        b = ConfigB.cached()

        assert a.value == "from_a"
        assert b.value == "from_b"
        assert a is not b

        # Caching B must not have affected A's cache.
        monkeypatch.setenv("VALUE", "ignored")
        a_again = ConfigA.cached()
        assert a_again is a
        assert a_again.value == "from_a"

    def test_subclass_does_not_inherit_parent_cache(self, monkeypatch) -> None:
        """A subclass of a cached subclass gets its own cache entry."""

        class Parent(DotEnvConfig):
            value: str = Field()

        class Child(Parent):
            pass

        monkeypatch.setenv("VALUE", "parent")
        parent = Parent.cached()

        monkeypatch.setenv("VALUE", "child")
        child = Child.cached()

        assert parent is not child
        assert parent.value == "parent"
        assert child.value == "child"

    def test_cached_returns_concrete_subclass_type(self, monkeypatch) -> None:
        """cached() is typed to return the concrete subclass, not the base."""

        class MyConfig(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "typed")

        config = MyConfig.cached()
        assert_type(config, MyConfig)
        assert config.value == "typed"

    def test_warning_logged_when_args_disagree_with_the_warm_cache(
        self, monkeypatch, caplog
    ) -> None:
        """cached() warns when a caller's args differ from the ones that populated the cache."""

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        Config.cached()

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            result = Config.cached(env="prod", override=False, env_dir=Path("/tmp"))

        assert result is Config.cached()
        assert any("arguments were ignored" in r.message for r in caplog.records)

    def test_repeating_the_arguments_the_cache_was_built_with_is_silent(
        self, monkeypatch, caplog
    ) -> None:
        """Asking for what you already got is not a mistake and must not be reported as one.

        The motivating case is an application accessor that must pass ``override=False`` (the
        process environment beats ``.env`` files, per 12-factor) on every call. Warning it every
        time emits a line per settings access for entirely correct usage — and a warning that
        fires on correct usage is one readers learn to filter out, costing it the job it exists
        for, which ``test_warning_logged_when_args_disagree_with_the_warm_cache`` still covers.

        Asserts on WHETHER anything was reported, never on the wording: the promise is silence,
        not a particular sentence, and a reworded message must not fail this test.
        """

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        first = Config.cached(env="prod", override=False, env_dir=Path("/tmp"))

        # Window opened AFTER the populating call, so only the repeats are observed.
        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            second = Config.cached(env="prod", override=False, env_dir=Path("/tmp"))
            third = Config.cached(env="prod", override=False, env_dir=Path("/tmp"))
            repeats_reported = list(caplog.records)

        assert second is first
        assert third is first
        assert repeats_reported == []

    def test_warm_cache_judges_requests_through_the_selector(self, monkeypatch, caplog) -> None:
        """The warm path resolves the environment the same way the cold path did.

        A selector-resolved cache holds env="prod"; the warm path must resolve the
        caller's (empty) arguments through the selector too, or every repeat call
        would compare that "prod" against the ambient `ENV` tier and report a
        disagreement that does not exist. A real change is still reported, so the
        comparison itself stays live.
        """

        class Config(DotEnvConfig):
            env_selector_var = "DOTENVMODEL_TEST_SELECTOR"
            value: str = Field(default="x")

        monkeypatch.setenv("DOTENVMODEL_TEST_SELECTOR", "prod")
        monkeypatch.setenv("ENV", "dev")
        warm = Config.cached()
        assert warm.loaded_with().env == "prod"

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            assert Config.cached() is warm
            repeats_reported = [r for r in caplog.records if "arguments were ignored" in r.message]

            monkeypatch.setenv("DOTENVMODEL_TEST_SELECTOR", "dev")
            assert Config.cached() is warm
            changed_reported = [r for r in caplog.records if "arguments were ignored" in r.message]

        assert repeats_reported == []
        assert len(changed_reported) == 1

    def test_warm_cached_survives_an_unresolvable_ambient_env(self, monkeypatch, caplog) -> None:
        """A stray ambient ENV must not break a warm cached() whose args are ignored anyway.

        The warm path resolves the caller's arguments ONLY to compare them with the
        recorded LoadParams for the disagreement warning. `resolve_env_name` rejects
        `ENV="../etc"` with ValueError (the path-traversal guard), so without the
        swallow a process that acquired a bad ambient ENV after the cache warmed would
        start raising from a call the contract says ignores its arguments entirely.

        This is the documented, correct half of the `except (OSError, ValueError)` at
        caching.py:241 — pinned so a future narrowing of that handler keeps it.
        """

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        warm = Config.cached()

        monkeypatch.setenv("ENV", "../etc")
        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            assert Config.cached() is warm
            # Unresolvable means nothing to compare, so nothing to report either.
            assert [r for r in caplog.records if "arguments were ignored" in r.message] == []

    def test_warm_cached_records_the_swallowed_resolution_failure_at_debug(
        self, monkeypatch, caplog
    ) -> None:
        """Swallowed does not mean invisible: the discarded error is logged at DEBUG.

        Silence is right for callers — the warm path ignores its arguments by
        contract — but a swallow with no trace at any level leaves someone debugging
        a mysteriously quiet cached() with nothing to find. DEBUG keeps normal
        operation silent while making the discarded exception recoverable on demand.
        """

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        warm = Config.cached()

        monkeypatch.setenv("ENV", "../etc")
        with caplog.at_level("DEBUG", logger="dotenvmodel"):
            caplog.clear()
            assert Config.cached() is warm

        swallowed = [r for r in caplog.records if "could not be resolved" in r.message]
        assert len(swallowed) == 1
        assert swallowed[0].levelname == "DEBUG"
        # exc_info is what makes the discarded ValueError recoverable at all.
        assert swallowed[0].exc_info is not None

    def test_warm_cached_swallow_does_not_extend_over_the_warning_itself(self, monkeypatch) -> None:
        """The swallow covers the resolution only, never the reporting.

        The handler exists for a deleted cwd (OSError) and a stray ambient ENV
        (ValueError) during `resolve_load_params` — see the test above. Extending it
        over `logger.warning(...)` would also swallow a failure raised while REPORTING
        a disagreement, erasing the diagnostic at the one moment it was about to be
        emitted, and leaving a formatting bug in that 11-argument call site permanently
        invisible.

        Simulated by making the logging call itself raise, which is what such a bug
        would do. The assertion is that it PROPAGATES: a broken warning is a real
        defect and must be loud, unlike an unresolvable argument set the warm path
        is contractually free to ignore.
        """

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        Config.cached()

        def _explode(*args: object, **kwargs: object) -> None:
            raise ValueError("formatting bug in the disagreement warning")

        monkeypatch.setattr("dotenvmodel.caching.logger.warning", _explode)

        # Arguments that DO disagree, so the warning path is genuinely reached.
        with pytest.raises(ValueError, match="formatting bug"):
            Config.cached(env="prod", override=True, env_dir=Path("/tmp"))

    def test_a_bare_reload_keeps_the_precedence_the_cache_was_loaded_with(
        self, monkeypatch, caplog
    ) -> None:
        """The SIGHUP shape: ``reload()`` with no arguments must not revert to the default precedence.

        A hot-reload handler calls ``reload()`` bare. If that silently reset precedence to
        whatever ``load()`` would default to, a running service would flip to the opposite
        configuration on a signal it was told was a no-op refresh — and an accessor
        passing ``override=False`` would then also start warning, having never changed.
        """

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        instance = Config.cached(override=False, env_dir=Path("/tmp"))
        expected = LoadParams(
            env="dev",
            override=False,
            env_dir=Path("/tmp"),
            read_dotfiles=True,
            load_local=True,
            read_environ=True,
        )
        assert instance.loaded_with() == expected

        instance.reload()

        assert instance.loaded_with() == expected
        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            assert Config.cached(override=False, env_dir=Path("/tmp")) is instance
            reported = list(caplog.records)
        assert reported == []

    def test_reload_with_new_env_updates_loaded_with(self, monkeypatch) -> None:
        """``reload(env=...)`` must update ``loaded_with()`` so a subsequent bare reload reuses it.

        Without this, ``reload(env="prod")`` leaves ``loaded_with()`` reporting the original
        env, a bare ``reload()`` silently reverts to it, and ``cached()`` warns on the
        env the instance actually holds because ``loaded_with()`` still says the old one.
        """

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        instance = Config.load(env="dev", override=False)
        assert instance.loaded_with() == LoadParams(
            env="dev",
            override=False,
            env_dir=Path.cwd(),
            read_dotfiles=True,
            load_local=True,
            read_environ=True,
        )

        instance.reload(env="prod")

        assert instance.loaded_with() == LoadParams(
            env="prod",
            override=False,
            env_dir=Path.cwd(),
            read_dotfiles=True,
            load_local=True,
            read_environ=True,
        )

        instance.reload()

        assert instance.loaded_with() == LoadParams(
            env="prod",
            override=False,
            env_dir=Path.cwd(),
            read_dotfiles=True,
            load_local=True,
            read_environ=True,
        )

    def test_a_reset_cache_is_not_judged_against_the_arguments_it_dropped(
        self, monkeypatch, caplog
    ) -> None:
        """After ``reset_cached()`` the next call repopulates, so it cannot disagree with anything."""

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        Config.cached(override=False)
        Config.reset_cached()
        # Repopulate OUTSIDE the window: a real load emits its own unrelated warnings (e.g. "no
        # .env files found"), and this test is about the warm path, not about loading.
        Config.cached(env="prod")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            Config.cached(env="prod")
            reported = list(caplog.records)

        assert reported == []

    def test_a_scoped_override_leaves_the_warm_cache_judged_as_before(
        self, monkeypatch, caplog
    ) -> None:
        """Exiting ``cached_override()`` restores the pre-override state, warnings included."""

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        Config.cached(override=False)
        with Config.cached_override(Config.load_from_dict({"VALUE": "y"})):
            pass

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            caplog.clear()
            Config.cached(override=False)
            agreeing = list(caplog.records)
            caplog.clear()
            Config.cached(env="prod")
            disagreeing = list(caplog.records)

        assert agreeing == []
        assert len(disagreeing) == 1

    def test_thread_safety_concurrent_first_access(self, monkeypatch) -> None:
        """Concurrent first callers all receive the same single instance.

        Deterministic rather than sleep-widened: the winning load is held open
        until all 8 workers have observed a cold cache, so the exclusion the
        module lock provides is exercised by construction, not by timing. A
        missing lock (two loaders) or a missing inner double-check releases the
        gate immediately so the test fails on the assertions below instead of
        stalling to a timeout.
        """

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "threaded")

        worker_count = 8
        all_cold = threading.Event()
        load_count = 0
        count_lock = threading.Lock()
        cold_threads: set[int] = set()
        cold_lock = threading.Lock()
        errors: list[BaseException] = []
        results: list[DotEnvConfig] = []

        original_get_cached = dotenvmodel.caching.get_cached
        original_load = Config.load

        def observing_get_cached(cls):
            """Record each distinct thread that sees *cls*'s cache still cold."""
            instance = original_get_cached(cls)
            if cls is Config and instance is None:
                with cold_lock:
                    cold_threads.add(threading.get_ident())
                    if len(cold_threads) == worker_count:
                        all_cold.set()
            return instance

        def counting_load(*args, **kwargs):
            nonlocal load_count
            with count_lock:
                load_count += 1
                if load_count > 1:
                    # A second loader means the lock is not excluding; open
                    # the gate so the run fails fast on load_count below.
                    all_cold.set()
            assert all_cold.wait(timeout=5), (
                "timed out waiting for dotenvmodel.caching.get_cached cold-cache observers"
            )
            return original_load(*args, **kwargs)

        monkeypatch.setattr(dotenvmodel.caching, "get_cached", observing_get_cached)
        monkeypatch.setattr(Config, "load", counting_load)

        barrier = threading.Barrier(worker_count)

        def worker() -> None:
            try:
                barrier.wait(timeout=5)
                instance = Config.cached()
                with cold_lock:
                    results.append(instance)
            except BaseException as exc:  # surfaced in the assertions below
                with cold_lock:
                    errors.append(exc)
                all_cold.set()

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(worker_count)]
        for t in threads:
            t.start()
        try:
            assert all_cold.wait(timeout=5), (
                f"not all {worker_count} workers observed a cold cache via "
                "dotenvmodel.caching.get_cached before the load completed"
            )
        finally:
            all_cold.set()
            for t in threads:
                t.join(timeout=10)

        assert not errors
        assert not any(t.is_alive() for t in threads), "a worker is still running"
        assert len(results) == worker_count
        first_instance = results[0]
        assert all(instance is first_instance for instance in results)
        assert load_count == 1

    def test_failed_first_load_unwinds_and_retry_succeeds(self, monkeypatch) -> None:
        """A first cached() call whose load() raises leaves the cache cold and the lock usable.

        Covers the unwind path: the lock is released on failure, no instance is
        installed, a retry after fixing the environment succeeds, and an
        unrelated class can still cached() afterwards (the global lock is not
        wedged by the failure).
        """

        class Config(DotEnvConfig):
            value: str = Field()

        class Other(DotEnvConfig):
            other_value: str = Field()

        monkeypatch.setenv("OTHER_VALUE", "other")

        # No VALUE set — the first cached() call raises.
        with pytest.raises(MissingFieldError):
            Config.cached()

        # Nothing was installed; the cache is still cold.
        assert not has_cached(Config)

        # The global lock was released. Probed from a DIFFERENT thread: with
        # an RLock, a same-thread re-acquire would succeed even if the unwind
        # path leaked a lock count owned by this thread, so only a
        # cross-thread acquisition proves the lock is truly free.
        done: list[str] = []
        probe = threading.Thread(target=lambda: done.append(Other.cached().other_value))
        probe.start()
        probe.join(timeout=10)
        assert not probe.is_alive(), "cross-thread cached() hung — lock not released on failure"
        assert done == ["other"]

        # Retry succeeds once the missing value appears.
        monkeypatch.setenv("VALUE", "recovered")
        config = Config.cached()
        assert config.value == "recovered"
        assert Config.cached() is config

    def test_cached_override_replaces_inside_with(self, monkeypatch) -> None:
        """cached_override() makes cached() return the override inside the with block."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "env")
        override = Config.load_from_dict({"VALUE": "override"})

        with Config.cached_override(override) as ctx:
            assert ctx is override
            assert Config.cached() is override

    def test_cached_override_restores_nothing_after_with(self, monkeypatch) -> None:
        """After the with block (nothing cached before), cache is cleared."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "fresh")
        override = Config.load_from_dict({"VALUE": "override"})

        with Config.cached_override(override):
            assert Config.cached() is override

        fresh = Config.cached()
        assert fresh is not override
        assert fresh.value == "fresh"

    def test_cached_override_restores_previous_after_with(self, monkeypatch) -> None:
        """After the with block, the previously cached instance is restored."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "original")
        original = Config.cached()

        override = Config.load_from_dict({"VALUE": "override"})

        with Config.cached_override(override):
            assert Config.cached() is override

        restored = Config.cached()
        assert restored is original
        assert restored.value == "original"

    def test_cached_override_restores_on_exception(self, monkeypatch) -> None:
        """Restoration happens even if the with block raises."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "original")
        original = Config.cached()

        override = Config.load_from_dict({"VALUE": "override"})

        with pytest.raises(RuntimeError, match="boom"), Config.cached_override(override):
            assert Config.cached() is override
            raise RuntimeError("boom")

        restored = Config.cached()
        assert restored is original
        assert restored.value == "original"

    def test_cached_override_independent_classes(self, monkeypatch) -> None:
        """Overriding one class does not affect another's cache."""

        class ConfigA(DotEnvConfig):
            value: str = Field()

        class ConfigB(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "a")
        a = ConfigA.cached()
        monkeypatch.setenv("VALUE", "b")
        b = ConfigB.cached()

        override_a = ConfigA.load_from_dict({"VALUE": "override_a"})

        with ConfigA.cached_override(override_a):
            assert ConfigA.cached() is override_a
            assert ConfigB.cached() is b

        assert ConfigA.cached() is a
        assert ConfigB.cached() is b

    def test_nested_cached_override_restores_lifo(self, monkeypatch) -> None:
        """Nested cached_override() blocks unwind in LIFO order back to the original instance."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "original")
        original = Config.cached()

        override_a = Config.load_from_dict({"VALUE": "override_a"})
        override_b = Config.load_from_dict({"VALUE": "override_b"})

        with Config.cached_override(override_a):
            assert Config.cached() is override_a
            with Config.cached_override(override_b):
                assert Config.cached() is override_b
            # Exiting the inner override restores the outer one.
            assert Config.cached() is override_a
        # Exiting the outer override restores the pre-existing instance.
        assert Config.cached() is original

    def test_nested_cached_override_restores_exact_cache_entries(self) -> None:
        """Nested overrides restore each prior record without dropping its deadline."""

        class Config(DotEnvConfig):
            value: str = Field(default="cached")

        original_entry = _CacheEntry(
            instance=Config.cached(), expires_at=dotenvmodel.caching._monotonic() + 3600
        )
        Config._cached_entry = original_entry
        override_a = Config.load_from_dict({"VALUE": "override_a"})
        override_b = Config.load_from_dict({"VALUE": "override_b"})

        with Config.cached_override(override_a):
            outer_entry = Config.__dict__["_cached_entry"]
            assert outer_entry.instance is override_a
            assert outer_entry.expires_at is None
            with Config.cached_override(override_b):
                assert Config.cached() is override_b
            assert Config.__dict__["_cached_entry"] is outer_entry

        assert Config.__dict__["_cached_entry"] is original_entry
        assert Config.cached() is original_entry.instance

    def test_nested_cached_override_cold_start_leaves_cache_cold(self, monkeypatch) -> None:
        """Nested overrides on a cold cache leave it cold; the next cached() loads fresh."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "from_env")

        override_a = Config.load_from_dict({"VALUE": "override_a"})
        override_b = Config.load_from_dict({"VALUE": "override_b"})

        with Config.cached_override(override_a):
            assert Config.cached() is override_a
            with Config.cached_override(override_b):
                assert Config.cached() is override_b
            assert Config.cached() is override_a

        # Nothing was cached before either override, so the cache is cold
        # again and the next cached() call loads from the environment.
        assert not has_cached(Config)
        fresh = Config.cached()
        assert fresh.value == "from_env"
        assert fresh is not override_a
        assert fresh is not override_b


class TestCachedLifecycle:
    """Tests for cache storage lifecycle and reentrancy safety."""

    def test_dynamic_class_and_cache_are_garbage_collected(self, monkeypatch) -> None:
        """A dynamically-created config class and its cached instance are reclaimed once unreachable."""
        import gc
        import weakref

        def make_and_cache() -> weakref.ReferenceType[type[DotEnvConfig]]:
            class Ephemeral(DotEnvConfig):
                value: str = Field(default="x")

            Ephemeral.cached()
            return weakref.ref(Ephemeral)

        class_ref = make_and_cache()
        gc.collect()
        assert class_ref() is None

    def test_reentrant_cached_call_raises_instead_of_recursing(self, monkeypatch) -> None:
        """Calling cached() reentrantly from post_load() raises RuntimeError.

        The internal lock is reentrant, so the nested call would not hang —
        it would see a cold cache and recurse into load() without bound.
        """
        monkeypatch.setenv("VALUE", "x")

        class Config(DotEnvConfig):
            value: str = Field(default="x")

            def post_load(self) -> list[ValidationError] | None:
                Config.cached()
                return None

        with pytest.raises(RuntimeError, match="Reentrant cached"):
            Config.cached()

    def test_cached_reflects_reload_on_instance(self, monkeypatch) -> None:
        """reload() on the cached instance is visible to subsequent cached() calls (shared reference)."""
        monkeypatch.setenv("VALUE", "first")

        class Config(DotEnvConfig):
            value: str = Field()

        config = Config.cached()
        assert config.value == "first"

        monkeypatch.setenv("VALUE", "second")
        config.reload()
        assert config.value == "second"

        again = Config.cached()
        assert again is config
        assert again.value == "second"

    def test_failed_reload_on_cached_instance_keeps_previous_values(self, monkeypatch) -> None:
        """A failed reload leaves the cached singleton's readers on the old, coherent state."""
        monkeypatch.setenv("VALUE", "first")

        class Config(DotEnvConfig):
            value: str = Field()
            port: int = Field(default=1, ge=1)

        config = Config.cached()

        monkeypatch.setenv("VALUE", "second")
        monkeypatch.setenv("PORT", "0")
        with pytest.raises(ConstraintViolationError):
            config.reload()

        assert Config.cached() is config
        assert config.value == "first"
        assert config.port == 1

    def test_base_class_has_no_cached_instance_entry(self) -> None:
        """The bare base class is never cached, and reset_cached() is a harmless no-op.

        The class attribute is a bare annotation (no assignment), so the base
        class never gains a cache entry of its own: ``has_cached(DotEnvConfig)``
        is False, and ``reset_cached()`` on the bare base class neither raises
        nor creates/deletes anything.
        """
        assert has_cached(DotEnvConfig) is False
        assert DotEnvConfig.is_cached() is False
        assert DotEnvConfig.peek_cached() is None

        DotEnvConfig.reset_cached()  # must not raise

        assert has_cached(DotEnvConfig) is False
        assert DotEnvConfig.is_cached() is False
        assert DotEnvConfig.peek_cached() is None

    def test_cache_introspection_is_read_only_and_never_loads(self) -> None:
        """is_cached()/peek_cached() inspect cache state without triggering load()."""

        class Config(DotEnvConfig):
            value: str = Field()  # required: load() would raise MissingFieldError

        assert Config.is_cached() is False
        assert Config.peek_cached() is None

    def test_cache_introspection_tracks_cached_and_reset_state(self, monkeypatch) -> None:
        monkeypatch.setenv("VALUE", "cached")

        class Config(DotEnvConfig):
            value: str = Field()

        cached = Config.cached()

        assert Config.is_cached() is True
        assert Config.peek_cached() is cached

        Config.reset_cached()

        assert Config.is_cached() is False
        assert Config.peek_cached() is None

    def test_cache_introspection_is_per_exact_class(self, monkeypatch) -> None:
        """A subclass of a cached class reports its own cold cache, not the parent's."""
        monkeypatch.setenv("VALUE", "parent")

        class Parent(DotEnvConfig):
            value: str = Field()

        class Child(Parent):
            pass

        Parent.cached()

        assert Child.is_cached() is False
        assert Child.peek_cached() is None

    def test_peek_cached_sees_an_active_override_and_its_restoration(self) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="cached")

        cached = Config.cached()
        override = Config.load_from_dict({"VALUE": "override"})

        with Config.cached_override(override):
            assert Config.is_cached() is True
            assert Config.peek_cached() is override

        assert Config.peek_cached() is cached


class TestCachedTtlDeclaration:
    """``cached_ttl`` is a validated class setting, never a field."""

    def test_every_accepted_spelling_is_class_state(self, clock) -> None:
        class SecondsConfig(DotEnvConfig):
            cached_ttl = 30.0
            value: str = Field(default="x")

        class IntegerSecondsConfig(DotEnvConfig):
            cached_ttl = 30
            value: str = Field(default="x")

        class DeltaConfig(DotEnvConfig):
            cached_ttl = timedelta(minutes=2)
            value: str = Field(default="x")

        for config_cls in (SecondsConfig, IntegerSecondsConfig, DeltaConfig):
            assert "cached_ttl" not in config_cls.get_fields()
            config_cls.cached()

        assert SecondsConfig.__dict__["_cached_entry"].expires_at == clock.now + 30.0
        assert IntegerSecondsConfig.__dict__["_cached_entry"].expires_at == clock.now + 30.0
        assert DeltaConfig.__dict__["_cached_entry"].expires_at == clock.now + 120.0

    def test_a_user_field_named_cache_ttl_is_unaffected(self) -> None:
        """The setting is ``cached_ttl``; a ``cache_ttl`` field keeps loading as a field."""

        class Config(DotEnvConfig):
            cached_ttl = 30.0
            cache_ttl: timedelta = Field()

        config = Config.load_from_dict({"CACHE_TTL": "1h30m"})

        assert config.cache_ttl == timedelta(hours=1, minutes=30)
        assert "cache_ttl" in Config.get_fields()
        assert "cached_ttl" not in Config.get_fields()

    @pytest.mark.parametrize(
        "declared",
        [True, False, "30", b"30", [30]],
        ids=["true", "false", "str", "bytes", "list"],
    )
    def test_unsupported_types_rejected_at_class_definition(self, declared: object) -> None:
        with pytest.raises(TypeError, match="cached_ttl"):
            # Deliberately invalid value: exercises the class-definition guard.
            class Config(DotEnvConfig):
                cached_ttl = declared  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]  # Deliberately invalid: exercises the class-definition guard.

    @pytest.mark.parametrize(
        "declared",
        [0, -1, 0.0, float("inf"), float("nan"), timedelta(0), timedelta(seconds=-5), 10**400],
        ids=[
            "zero",
            "negative",
            "zero-float",
            "inf",
            "nan",
            "zero-delta",
            "negative-delta",
            "overflow",
        ],
    )
    def test_non_positive_or_non_finite_values_rejected_at_class_definition(
        self, declared: object
    ) -> None:
        with pytest.raises(ValueError, match="cached_ttl"):
            # Deliberately invalid value: exercises the class-definition guard.
            class Config(DotEnvConfig):
                cached_ttl = declared  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]  # Deliberately invalid: exercises the class-definition guard.

    def test_invalid_value_from_a_plain_mixin_is_rejected(self) -> None:
        """The effective MRO value is validated, so a reused mixin cannot bypass the guard."""

        class InvalidTtl:
            cached_ttl = -1

        with pytest.raises(ValueError, match="cached_ttl"):

            class Config(InvalidTtl, DotEnvConfig):
                value: str = Field(default="x")

    def test_reassigned_value_is_revalidated_before_populating(self) -> None:
        """``cached_ttl`` is ordinary class state: a later invalid assignment fails at use."""

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        Config.cached_ttl = -5.0

        with pytest.raises(ValueError, match=r"Config\.cached_ttl"):
            Config.cached()

        assert not has_cached(Config)

    def test_annotation_only_reserved_class_setting_is_rejected(self) -> None:
        """Bare non-ClassVar annotations on reserved settings fail instead of vanishing."""
        with pytest.raises(TypeError, match=r"BadTtl\.cached_ttl.*reserved.*Field\(alias="):

            class BadTtl(DotEnvConfig):
                cached_ttl: int  # pyright: ignore[reportIncompatibleVariableOverride]  # ty: ignore[incompatible-attribute-override]  # Deliberately exercises the reserved-setting guard.

        with pytest.raises(TypeError, match=r"BadPrefix\.env_prefix.*reserved.*Field\(alias="):

            class BadPrefix(DotEnvConfig):
                env_prefix: str  # pyright: ignore[reportIncompatibleVariableOverride]  # ty: ignore[incompatible-attribute-override]  # Deliberately exercises the reserved-setting guard.

        with pytest.raises(TypeError, match=r"QuotedTtl\.cached_ttl.*reserved"):

            class QuotedTtl(DotEnvConfig):
                cached_ttl: "int"  # pyright: ignore[reportIncompatibleVariableOverride]  # ty: ignore[incompatible-attribute-override]  # Deliberately exercises PEP 563 / string annotation handling.

    @pytest.mark.parametrize(
        "marker",
        [Field(), Required, ...],
        ids=["field", "required", "ellipsis"],
    )
    def test_annotated_field_marker_on_reserved_setting_is_rejected(self, marker: object) -> None:
        """``Field()`` / ``Required`` / ``...`` on a reserved setting reports the reservation."""
        with pytest.raises(TypeError, match=r"Config\.cached_ttl.*reserved.*Field\(alias="):

            class Config(DotEnvConfig):
                cached_ttl: timedelta = marker  # pyright: ignore[reportAssignmentType,reportIncompatibleVariableOverride]  # ty: ignore[invalid-assignment,incompatible-attribute-override]  # Deliberately exercises the reserved-setting guard.

    @pytest.mark.parametrize(
        "marker",
        [Field(), Required, ...],
        ids=["field", "required", "ellipsis"],
    )
    def test_unannotated_field_marker_on_reserved_setting_is_rejected(self, marker: object) -> None:
        """Unannotated ``cached_ttl = Field()`` / ``Required`` / ``...`` is rejected clearly."""
        with pytest.raises(TypeError, match=r"Config\.cached_ttl.*reserved.*Field\(alias="):

            class Config(DotEnvConfig):
                cached_ttl = marker  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]  # Deliberately exercises the reserved-setting guard.

    def test_field_marker_inherited_from_plain_mixin_is_rejected(self) -> None:
        """A plain mixin assigning ``Field()`` to a reserved setting fails clearly."""

        class Mixin:
            cached_ttl = Field()

        with pytest.raises(TypeError, match=r"Config\.cached_ttl.*reserved.*Field\(alias="):

            class Config(Mixin, DotEnvConfig):
                value: str = Field(default="x")

    def test_bare_classvar_redeclaration_inherits_setting_cleanly(self) -> None:
        """A bare ``ClassVar[...]`` redeclaration without ``=`` keeps inheriting the setting."""

        class Base(DotEnvConfig):
            cached_ttl = 45.0
            value: str = Field(default="x")

        class Child(Base):
            cached_ttl: ClassVar[float | timedelta | None]

        class QuotedChild(Base):
            cached_ttl: "ClassVar[float | timedelta | None]"

        assert Child.cached_ttl == 45.0
        assert "cached_ttl" not in Child.get_fields()
        assert QuotedChild.cached_ttl == 45.0
        assert "cached_ttl" not in QuotedChild.get_fields()


class TestCachedTtlExpiration:
    """Cached instances expire on their monotonic deadline and refresh on demand."""

    def test_expires_once_the_declared_ttl_has_elapsed(self, clock, monkeypatch) -> None:
        """At the deadline the next call loads again; before it the cache is reused."""

        class SecondsConfig(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field()

        class DeltaConfig(DotEnvConfig):
            cached_ttl = timedelta(seconds=10)
            value: str = Field()

        for config_cls in (SecondsConfig, DeltaConfig):
            monkeypatch.setenv("VALUE", f"first-{config_cls.__name__}")
            first = config_cls.cached()

            clock.advance(9.999)
            assert config_cls.cached() is first

            clock.advance(0.001)  # exactly at the deadline
            monkeypatch.setenv("VALUE", f"second-{config_cls.__name__}")
            refreshed = config_cls.cached()

            assert refreshed is not first
            assert refreshed.value == f"second-{config_cls.__name__}"
            assert config_cls.cached() is refreshed

    def test_a_refresh_is_visible_at_debug(self, clock, caplog) -> None:
        """A quiet TTL refresh still leaves a trace for whoever asks why it reloaded."""

        class Config(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field(default="x")

        Config.cached()
        clock.advance(10.0)

        with caplog.at_level("DEBUG", logger="dotenvmodel"):
            caplog.clear()
            Config.cached()

        refresh_logs = [r for r in caplog.records if "refreshing the expired" in r.message]
        assert len(refresh_logs) == 1
        assert refresh_logs[0].levelname == "DEBUG"
        assert "Config" in refresh_logs[0].getMessage()

    def test_probes_report_an_expired_entry_without_discarding_it(self, clock) -> None:
        """``is_cached()`` / ``peek_cached()`` turn cold on expiry but stay read-only."""

        class Config(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field(default="x")

        Config.cached()
        entry = Config.__dict__["_cached_entry"]
        clock.advance(10.0)

        assert Config.is_cached() is False
        assert Config.peek_cached() is None
        assert not has_cached(Config)
        assert Config.__dict__["_cached_entry"] is entry

    def test_a_class_without_a_ttl_never_reads_the_clock(self, clock) -> None:
        """The default (no TTL) path pays nothing: no deadline, no clock reads."""

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        cached = Config.cached()

        assert Config.cached() is cached
        assert Config.is_cached() is True
        assert Config.peek_cached() is cached
        assert clock.reads == 0

    def test_deadline_is_measured_from_when_the_load_returns(
        self, clock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A slow load must not eat into the instance's usable lifetime."""

        class Config(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field(default="x")

        original_load = Config.load

        def slow_load(*args, **kwargs):
            clock.advance(100.0)
            return original_load(*args, **kwargs)

        monkeypatch.setattr(Config, "load", slow_load)

        cached = Config.cached()

        # The deadline is anchored after the 100s load, so the instance is
        # still live now and for its full declared TTL afterwards.
        assert Config.peek_cached() is cached
        clock.advance(9.999)
        assert Config.cached() is cached

        clock.advance(0.001)
        assert Config.cached() is not cached

    def test_a_failed_refresh_refuses_the_stale_instance_and_releases_it(
        self, clock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A refresh that raises propagates, pins nothing, and the next call can succeed."""
        import gc
        import weakref

        class Config(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field()

        monkeypatch.setenv("VALUE", "first")
        expired = Config.cached()
        expired_ref = weakref.ref(expired)
        del expired

        clock.advance(10.0)
        monkeypatch.delenv("VALUE")
        with pytest.raises(MissingFieldError):
            Config.cached()

        # The expired instance is not kept alive by a pinned cache record.
        gc.collect()
        assert expired_ref() is None

        monkeypatch.setenv("VALUE", "recovered")
        recovered = Config.cached()

        assert recovered.value == "recovered"
        assert Config.cached() is recovered

    def test_invalid_ttl_on_refresh_evicts_before_validation(self, clock) -> None:
        """An expired record is not pinned when a later TTL assignment is invalid."""

        class Config(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field(default="x")

        Config.cached()
        clock.advance(10.0)
        Config.cached_ttl = -1.0

        with pytest.raises(ValueError, match=r"Config\.cached_ttl"):
            Config.cached()

        assert "_cached_entry" not in Config.__dict__

        Config.cached_ttl = 5.0
        assert Config.cached().value == "x"

    def test_refresh_uses_the_arguments_of_the_call_that_expires(
        self, clock, tmp_path: Path
    ) -> None:
        """A TTL refresh is a new load, not a reuse of the expired load's arguments."""

        class Config(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field()

        (tmp_path / ".env.dev").write_text("VALUE=from-dev\n", encoding="utf-8")
        (tmp_path / ".env.prod").write_text("VALUE=from-prod\n", encoding="utf-8")
        first = Config.cached(env="dev", env_dir=tmp_path, read_environ=False, load_local=False)
        assert first.value == "from-dev"

        clock.advance(10.0)
        refreshed = Config.cached(
            env="prod", env_dir=tmp_path, read_environ=False, load_local=False
        )

        assert refreshed is not first
        assert refreshed.value == "from-prod"
        assert refreshed.loaded_with().env == "prod"

    def test_reload_does_not_extend_the_deadline(self, clock, monkeypatch) -> None:
        """``reload()`` refreshes values in place; the TTL clock keeps running."""

        class Config(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field()

        monkeypatch.setenv("VALUE", "first")
        cached = Config.cached()

        clock.advance(9.0)
        monkeypatch.setenv("VALUE", "reloaded")
        cached.reload()
        assert cached.value == "reloaded"
        assert Config.cached() is cached

        clock.advance(1.0)  # the original deadline, unaffected by the reload
        assert Config.peek_cached() is None
        monkeypatch.setenv("VALUE", "after_expiry")
        refreshed = Config.cached()

        assert refreshed is not cached
        assert refreshed.value == "after_expiry"

    def test_override_never_expires_and_restores_the_expired_entry(self, clock) -> None:
        """An override outlives any TTL while active, and exiting never rejuvenates."""

        class Config(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field(default="cached")

        expired = Config.cached()
        clock.advance(10.0)
        override = Config.load_from_dict({"VALUE": "override"})

        with Config.cached_override(override):
            clock.advance(1_000.0)  # far past the class TTL
            assert Config.cached() is override
            assert Config.peek_cached() is override

        # The pre-override record comes back untouched, deadline included, so
        # it is still expired rather than silently revived for another TTL.
        assert Config.peek_cached() is None
        assert Config.cached() is not expired
        assert Config.cached() is not override

    def test_subclasses_inherit_and_override_the_ttl_independently(
        self, clock, monkeypatch
    ) -> None:
        """Each exact class owns a cache slot governed by its own effective TTL."""

        class Parent(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field()

        class InheritingChild(Parent):
            pass

        class NeverExpiringChild(Parent):
            cached_ttl = None

        monkeypatch.setenv("VALUE", "x")
        parent = Parent.cached()
        inheriting = InheritingChild.cached()
        never_expiring = NeverExpiringChild.cached()

        clock.advance(10.0)

        assert Parent.peek_cached() is None
        assert InheritingChild.peek_cached() is None
        assert NeverExpiringChild.peek_cached() is never_expiring
        assert Parent.cached() is not parent
        assert InheritingChild.cached() is not inheriting
        assert NeverExpiringChild.cached() is never_expiring

    def test_reentrant_cached_during_an_expired_refresh_raises(self, clock, monkeypatch) -> None:
        """The reentrancy guard also covers the refresh path, not just the cold one."""

        class Config(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field(default="x")
            reenter = False

            def post_load(self) -> list[ValidationError] | None:
                if Config.reenter:
                    Config.cached()
                return None

        monkeypatch.setenv("VALUE", "x")
        Config.cached()

        Config.reenter = True
        clock.advance(10.0)

        with pytest.raises(RuntimeError, match="Reentrant cached"):
            Config.cached()

        # The failed refresh left the cache cold rather than pinning a dead entry.
        assert not has_cached(Config)


class TestCachedTtlConcurrency:
    """Expiry stays single-flight under concurrent contention, without sleeps."""

    def test_expired_entry_refreshes_exactly_once_under_contention(
        self, clock, monkeypatch
    ) -> None:
        """Eight threads hitting an expired cache provoke exactly one load.

        Deterministic rather than timing-widened: the winning refresh is held
        open until all eight workers have observed the expiry through the
        module's ``get_cached`` seam, so the double-checked lock is exercised
        by construction. If single-flight breaks and a second refresh starts,
        the gate opens immediately so the run fails on the count and identity
        assertions rather than stalling.
        """

        class Config(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field()

        monkeypatch.setenv("VALUE", "first")
        first = Config.cached()
        clock.advance(10.0)

        worker_count = 8
        all_expired = threading.Event()
        expired_threads: set[int] = set()
        guard = threading.Lock()
        refresh_count = 0
        errors: list[BaseException] = []
        results: list[DotEnvConfig] = []

        original_get_cached = dotenvmodel.caching.get_cached
        original_load = Config.load

        def observing_get_cached(cls):
            """Record each distinct thread that sees *cls*'s cache expired/cold."""
            instance = original_get_cached(cls)
            if cls is Config and instance is None:
                with guard:
                    expired_threads.add(threading.get_ident())
                    if len(expired_threads) == worker_count:
                        all_expired.set()
            return instance

        def counting_load(*args, **kwargs):
            nonlocal refresh_count
            with guard:
                refresh_count += 1
                if refresh_count > 1:
                    # A second loader means the refresh was not single-flight;
                    # open the gate so the run fails on refresh_count below.
                    all_expired.set()
            assert all_expired.wait(timeout=5), (
                "timed out waiting for every worker to observe the expired cache"
            )
            return original_load(*args, **kwargs)

        monkeypatch.setattr(dotenvmodel.caching, "get_cached", observing_get_cached)
        monkeypatch.setattr(Config, "load", counting_load)

        barrier = threading.Barrier(worker_count)

        def worker() -> None:
            try:
                barrier.wait(timeout=5)
                instance = Config.cached()
                with guard:
                    results.append(instance)
            except BaseException as exc:  # surfaced in the assertions below
                with guard:
                    errors.append(exc)
                all_expired.set()

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(worker_count)]
        for thread in threads:
            thread.start()
        try:
            assert all_expired.wait(timeout=5), (
                f"not all {worker_count} workers observed the expired cache"
            )
        finally:
            all_expired.set()
            for thread in threads:
                thread.join(timeout=10)

        assert not errors
        assert not any(thread.is_alive() for thread in threads), "a worker is still running"
        assert len(results) == worker_count
        refreshed = results[0]
        assert all(instance is refreshed for instance in results)
        assert refreshed is not first
        assert refresh_count == 1


class TestHookReentrancy:
    """Cache access from load() / post_load() / validator hooks.

    Cross-class cache operations from a hook are supported (the internal lock
    is reentrant); same-class operations from within that class's own
    in-flight load raise RuntimeError.
    """

    def test_cross_class_cached_from_post_load_completes(self, monkeypatch) -> None:
        """A post_load() hook calling cached() on a DIFFERENT cold class completes; both cache."""
        monkeypatch.setenv("A_VALUE", "from_a")
        monkeypatch.setenv("B_VALUE", "from_b")

        class ConfigB(DotEnvConfig):
            b_value: str = Field()

        seen: list[DotEnvConfig] = []

        class ConfigA(DotEnvConfig):
            a_value: str = Field()

            def post_load(self) -> list[ValidationError] | None:
                seen.append(ConfigB.cached())
                return None

        a = ConfigA.cached()
        assert a.a_value == "from_a"

        # Both classes are cached, and the instance the hook received is the
        # one B.cached() returns afterwards.
        assert len(seen) == 1
        assert seen[0] is ConfigB.cached()
        assert ConfigB.cached().b_value == "from_b"

    def test_cross_class_reset_and_override_from_post_load_work(self, monkeypatch) -> None:
        """A hook may reset_cached() / cached_override() a DIFFERENT class mid-load."""
        monkeypatch.setenv("A_VALUE", "from_a")
        monkeypatch.setenv("B_VALUE", "from_b_env")

        class ConfigB(DotEnvConfig):
            b_value: str = Field()

        b_env_instance = ConfigB.cached()
        assert b_env_instance.b_value == "from_b_env"
        b_override = ConfigB.load_from_dict({"B_VALUE": "b_override"})

        observations: list[DotEnvConfig] = []

        class ConfigA(DotEnvConfig):
            a_value: str = Field()

            def post_load(self) -> list[ValidationError] | None:
                ConfigB.reset_cached()
                with ConfigB.cached_override(b_override):
                    observations.append(ConfigB.cached())
                return None

        a = ConfigA.cached()
        assert a.a_value == "from_a"
        assert observations == [b_override]

        # The override exited inside the hook; B had no pre-override entry
        # (the hook reset it), so B is cold again and reloads from the env.
        monkeypatch.setenv("B_VALUE", "from_b_fresh")
        fresh_b = ConfigB.cached()
        assert fresh_b.b_value == "from_b_fresh"
        assert fresh_b is not b_env_instance
        assert fresh_b is not b_override

    def test_reset_cached_from_own_post_load_raises(self, monkeypatch) -> None:
        """reset_cached() for the SAME class from its own in-flight load raises RuntimeError."""
        monkeypatch.setenv("VALUE", "x")

        class Config(DotEnvConfig):
            value: str = Field(default="x")

            def post_load(self) -> list[ValidationError] | None:
                Config.reset_cached()
                return None

        with pytest.raises(RuntimeError, match="silently undo this reset"):
            Config.cached()

    def test_cached_override_from_own_post_load_raises(self, monkeypatch) -> None:
        """cached_override() for the SAME class from its own in-flight load raises RuntimeError."""
        monkeypatch.setenv("VALUE", "x")

        class Config(DotEnvConfig):
            value: str = Field(default="x")

            def post_load(self) -> list[ValidationError] | None:
                # Bare construction: load_from_dict() would re-run post_load
                # and recurse; the override instance need not be loaded.
                with Config.cached_override(Config()):
                    pass
                return None

        with pytest.raises(RuntimeError, match="silently discard the override"):
            Config.cached()

    def test_same_class_cached_from_field_validator_raises(self, monkeypatch) -> None:
        """A field validator calling cached() on the SAME class raises RuntimeError."""
        monkeypatch.setenv("VALUE", "x")

        def reentrant_validator(value: str, context: ValidatorContext) -> str:
            Config.cached()
            return value

        class Config(DotEnvConfig):
            value: str = Field(default="x", validator=reentrant_validator)

        with pytest.raises(RuntimeError, match="Reentrant cached"):
            Config.cached()

    def test_circular_cross_class_chain_raises_and_unwinds(self, monkeypatch) -> None:
        """A circular hook chain (A loads B, B loads A) raises RuntimeError and unwinds cleanly.

        Documented behavior: the nested B.cached() runs on the same thread
        (the lock is reentrant), so B's hook calling A.cached() collapses back
        onto A — which is in this thread's loading set — and is reported as a
        same-class reentrancy error. The exception must propagate through both
        nested load frames with the loading set cleaned and the lock fully
        released: neither class is cached afterwards, and an unrelated class
        can still cached().
        """
        monkeypatch.setenv("A_VALUE", "from_a")
        monkeypatch.setenv("B_VALUE", "from_b")
        monkeypatch.setenv("C_VALUE", "from_c")

        class ConfigB(DotEnvConfig):
            b_value: str = Field()

            def post_load(self) -> list[ValidationError] | None:
                ConfigA.cached()
                return None

        class ConfigA(DotEnvConfig):
            a_value: str = Field()

            def post_load(self) -> list[ValidationError] | None:
                ConfigB.cached()
                return None

        class ConfigC(DotEnvConfig):
            c_value: str = Field()

        with pytest.raises(RuntimeError, match="Reentrant cached"):
            ConfigA.cached()

        # Both load frames unwound: nothing was cached for either class...
        assert not has_cached(ConfigA)
        assert not has_cached(ConfigB)

        # ...the loading set was cleaned (a retry raises the circularity
        # error again rather than a stale-set false positive)...
        with pytest.raises(RuntimeError, match="Reentrant cached"):
            ConfigA.cached()

        # ...and the global lock was fully released. Probed from a DIFFERENT
        # thread: with an RLock, a same-thread re-acquire would succeed even
        # if the unwind path leaked a lock count owned by this thread, so
        # only a cross-thread acquisition proves the lock is truly free.
        done: list[str] = []
        probe = threading.Thread(target=lambda: done.append(ConfigC.cached().c_value))
        probe.start()
        probe.join(timeout=10)
        assert not probe.is_alive(), "cross-thread cached() hung — lock not fully released"
        assert done == ["from_c"]

    def test_reset_cached_from_own_field_validator_raises(self, monkeypatch) -> None:
        """A field validator calling reset_cached() on the SAME class raises RuntimeError.

        Pins the validator-path guard: the RuntimeError must bubble through
        the validator wrapper (non-sensitive fields re-raise only
        ValueError/TypeError as ConstraintViolationError; other exceptions
        propagate unchanged).
        """
        monkeypatch.setenv("VALUE", "x")

        def resetting_validator(value: str, context: ValidatorContext) -> str:
            Config.reset_cached()
            return value

        class Config(DotEnvConfig):
            value: str = Field(default="x", validator=resetting_validator)

        with pytest.raises(RuntimeError, match="silently undo this reset"):
            Config.cached()

    def test_cached_override_from_own_field_validator_raises(self, monkeypatch) -> None:
        """A field validator entering cached_override() on the SAME class raises RuntimeError."""
        monkeypatch.setenv("VALUE", "x")

        def overriding_validator(value: str, context: ValidatorContext) -> str:
            # Bare construction: load_from_dict() would re-run the validator
            # and recurse; the override instance need not be loaded.
            with Config.cached_override(Config()):
                pass
            return value

        class Config(DotEnvConfig):
            value: str = Field(default="x", validator=overriding_validator)

        with pytest.raises(RuntimeError, match="silently discard the override"):
            Config.cached()

    def test_nested_config_field_hook_reentrancy_raises(self, monkeypatch) -> None:
        """A nested config field's own post_load() calling its own cached() raises RuntimeError.

        Nested DotEnvConfig fields load via _process_field() ->
        _field_pipeline._load_fields(), which does NOT mark the nested class in the loading
        set, so the first B.cached() call from B's post_load() starts a fresh
        full load of B; that recursive load's hook calls B.cached() again and
        collapses onto the now-marked B, raising. The RuntimeError propagates
        through both load frames: neither class is cached afterwards.
        """
        monkeypatch.setenv("B_VALUE", "from_b")

        class ConfigB(DotEnvConfig):
            b_value: str = Field()

            def post_load(self) -> list[ValidationError] | None:
                ConfigB.cached()
                return None

        class ConfigA(DotEnvConfig):
            b: ConfigB

        with pytest.raises(RuntimeError, match="Reentrant cached"):
            ConfigA.cached()

        assert not has_cached(ConfigA)
        assert not has_cached(ConfigB)


class TestCachedStateFixture:
    """Tests proving the conftest.py autouse fixture correctly restores cached state.

    We drive the fixture's generator function manually (call it, advance past
    ``yield`` with ``next()``, mutate state, then trigger teardown with
    ``next()`` again) instead of using ``pytester``. This directly tests the
    actual fixture function from ``tests/conftest.py`` (not a duplicate in a
    nested conftest), is simpler with no plugin configuration, and faithfully
    simulates pytest's own behavior of calling ``next(gen)`` in a finally
    block to run teardown even when the test body raises.
    """

    def test_cached_entry_excluded_from_get_fields(self) -> None:
        """``_cached_entry`` is not swept into ``get_fields()`` by the metaclass."""

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        fields = Config.get_fields()
        assert "_cached_entry" not in fields
        assert "_loaded" not in fields
        assert "_load_params" not in fields

    def test_fixture_removes_new_cached_entry(self) -> None:
        """The fixture removes cached entries that did not exist before the test."""
        from tests.conftest import _snapshot_and_restore_cached_state

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        gen = _snapshot_and_restore_cached_state()
        next(gen)  # setup — snapshot taken (Config has no cached entry)

        Config.cached()
        assert "_cached_entry" in Config.__dict__

        with pytest.raises(StopIteration):
            next(gen)  # teardown

        assert "_cached_entry" not in Config.__dict__

    def test_fixture_restores_previous_cached_value(self) -> None:
        """The fixture restores a pre-existing cached value after the test."""
        from tests.conftest import _snapshot_and_restore_cached_state

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        original = Config.cached()

        gen = _snapshot_and_restore_cached_state()
        next(gen)  # setup — snapshot records Config's cached entry

        override = Config.load_from_dict({"VALUE": "override"})
        Config._cached_entry = _CacheEntry(instance=override)
        assert Config.__dict__["_cached_entry"].instance is override

        with pytest.raises(StopIteration):
            next(gen)  # teardown

        assert Config.__dict__["_cached_entry"].instance is original

    def test_fixture_restores_even_when_test_raises(self) -> None:
        """The fixture's teardown runs and restores state even when the test body raises.

        We simulate pytest's behavior of calling ``next(gen)`` in a finally
        block: the teardown code after ``yield`` executes regardless of
        whether the test body raised an exception.
        """
        from tests.conftest import _snapshot_and_restore_cached_state

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        gen = _snapshot_and_restore_cached_state()
        next(gen)  # setup

        Config.cached()
        assert "_cached_entry" in Config.__dict__

        try:
            try:
                raise RuntimeError("simulated test failure")
            finally:
                with contextlib.suppress(StopIteration):
                    next(gen)  # teardown runs despite the exception
        except RuntimeError:
            pass  # expected — the simulated test failure

        assert "_cached_entry" not in Config.__dict__

    def test_fixture_removes_base_class_entry_added_after_setup(self) -> None:
        """The fixture removes a ``_cached_entry`` entry added to DotEnvConfig itself mid-test."""
        from tests.conftest import _snapshot_and_restore_cached_state

        assert "_cached_entry" not in DotEnvConfig.__dict__  # precondition

        gen = _snapshot_and_restore_cached_state()
        next(gen)  # setup — base class has no entry in the snapshot

        try:
            sentinel = DotEnvConfig()
            DotEnvConfig._cached_entry = _CacheEntry(instance=sentinel)
            assert DotEnvConfig.__dict__["_cached_entry"].instance is sentinel

            with pytest.raises(StopIteration):
                next(gen)  # teardown

            assert "_cached_entry" not in DotEnvConfig.__dict__
        finally:
            # These tests mutate DotEnvConfig itself — never poison the base
            # class for later tests, even if this one fails.
            if "_cached_entry" in DotEnvConfig.__dict__:
                delattr(DotEnvConfig, "_cached_entry")

    def test_type_hints_resolve_on_base_and_subclasses(self) -> None:
        """``typing.get_type_hints()`` works on DotEnvConfig and user subclasses.

        The ``_cached_entry`` bare ClassVar annotation is inherited by every
        subclass, so a name it references that is not importable at runtime
        breaks standard introspection for every consumer config class.
        """

        class Config(DotEnvConfig):
            value: str = Field(default="x")

        base_hints = typing.get_type_hints(DotEnvConfig)
        assert "cached_ttl" in base_hints
        assert typing.get_type_hints(Config)["value"] is str

    def test_fixture_restores_base_class_entry_present_before_setup(self) -> None:
        """The fixture restores a pre-existing base-class entry that was changed mid-test."""
        from tests.conftest import _snapshot_and_restore_cached_state

        original = DotEnvConfig()
        replacement = DotEnvConfig()

        DotEnvConfig._cached_entry = _CacheEntry(instance=original)
        try:
            gen = _snapshot_and_restore_cached_state()
            next(gen)  # setup — snapshot records base entry = original

            DotEnvConfig._cached_entry = _CacheEntry(instance=replacement)
            assert DotEnvConfig.__dict__["_cached_entry"].instance is replacement

            with pytest.raises(StopIteration):
                next(gen)  # teardown

            assert DotEnvConfig.__dict__["_cached_entry"].instance is original
        finally:
            # The base class had no entry before this test — remove whatever
            # remains so later tests are not poisoned.
            if "_cached_entry" in DotEnvConfig.__dict__:
                delattr(DotEnvConfig, "_cached_entry")


# Child programs for the deadlock regression tests. Each is self-contained:
# it sets field values via os.environ, defines its config classes at module
# level, exercises one cross-class cache operation from a load hook, and
# prints the CHILD_OK sentinel on success. Pre-fix (non-reentrant lock) each
# of these self-deadlocked the only thread; post-fix they complete in ~1s.
_CHILD_CROSS_CLASS_CACHED = textwrap.dedent(
    """
    import os

    os.environ["A_VALUE"] = "from_a"
    os.environ["B_VALUE"] = "from_b"

    from dotenvmodel import DotEnvConfig, Field


    class ConfigB(DotEnvConfig):
        b_value: str = Field()


    class ConfigA(DotEnvConfig):
        a_value: str = Field()

        def post_load(self):
            ConfigB.cached()
            return None


    a = ConfigA.cached()
    assert a.a_value == "from_a"
    assert ConfigB.cached().b_value == "from_b"
    print("CHILD_OK")
    """
)

_CHILD_CROSS_CLASS_RESET = textwrap.dedent(
    """
    import os

    os.environ["A_VALUE"] = "from_a"
    os.environ["B_VALUE"] = "from_b"

    from dotenvmodel import DotEnvConfig, Field


    class ConfigB(DotEnvConfig):
        b_value: str = Field()


    b_cached = ConfigB.cached()


    class ConfigA(DotEnvConfig):
        a_value: str = Field()

        def post_load(self):
            ConfigB.reset_cached()
            return None


    ConfigA.cached()
    assert not ConfigB.__dict__.get("_cached_entry")
    print("CHILD_OK")
    """
)

_CHILD_CROSS_CLASS_OVERRIDE = textwrap.dedent(
    """
    import os

    os.environ["A_VALUE"] = "from_a"

    from dotenvmodel import DotEnvConfig, Field


    class ConfigB(DotEnvConfig):
        b_value: str = Field(default="b_default")


    b_override = ConfigB.load_from_dict({"B_VALUE": "b_override"})


    class ConfigA(DotEnvConfig):
        a_value: str = Field()

        def post_load(self):
            with ConfigB.cached_override(b_override):
                assert ConfigB.cached() is b_override
            return None


    ConfigA.cached()
    print("CHILD_OK")
    """
)


class TestCrossClassDeadlockRegression:
    """Regression tests for the pre-RLock cross-class deadlocks.

    Each scenario runs in its own subprocess (hermetic): if the fix regresses,
    the child hangs on the lock and is killed by the timeout, rather than
    wedging this pytest process's module-level cache lock for the rest of the
    session. cwd is a tmp dir so no project .env files interfere.
    """

    @pytest.mark.parametrize(
        "program",
        [
            _CHILD_CROSS_CLASS_CACHED,
            _CHILD_CROSS_CLASS_RESET,
            _CHILD_CROSS_CLASS_OVERRIDE,
        ],
        ids=["cross-class-cached", "cross-class-reset-cached", "cross-class-cached-override"],
    )
    def test_cross_class_hook_scenarios_complete(self, tmp_path, program: str) -> None:
        try:
            result = subprocess.run(
                [sys.executable, "-c", program],
                timeout=60,  # Generous so slow CI doesn't flake; healthy runs take ~1s.
                capture_output=True,
                text=True,
                cwd=tmp_path,
                # Point .env discovery at the empty tmp dir so a stray
                # DOTENV_DIR in the ambient environment cannot inject files.
                env={**os.environ, "DOTENV_DIR": str(tmp_path)},
            )
        except subprocess.TimeoutExpired:
            pytest.fail(
                "child process timed out after 60s — possible deadlock "
                "regression in cross-class cache access from a load hook"
            )
        assert result.returncode == 0, f"child failed:\n{result.stderr}"
        assert "CHILD_OK" in result.stdout


class TestCachedNonBoolOptions:
    """cached() rejects non-bool load knobs on every path before touching cache state or files."""

    @staticmethod
    def _assert_option_error(
        exc_info: pytest.ExceptionInfo[TypeError], option_name: str, invalid: Any
    ) -> None:
        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize(
        "option_name", ["override", "read_dotfiles", "read_environ", "load_local"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_cached_rejects_non_bool_options_on_cold_path(
        self, tmp_path: Path, option_name: str, invalid: Any
    ) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="x")

        kwargs: dict[str, Any] = {option_name: invalid, "env_dir": tmp_path / "missing"}

        with pytest.raises(TypeError) as exc_info:
            Config.cached(**kwargs)

        self._assert_option_error(exc_info, option_name, invalid)
        assert not Config.is_cached()

    @pytest.mark.parametrize(
        "option_name", ["override", "read_dotfiles", "read_environ", "load_local"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_cached_rejects_non_bool_options_on_warm_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, option_name: str, invalid: Any
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "CACHED_WARM_BOOL_"
            value: str = Field(default="x")

        monkeypatch.setenv("CACHED_WARM_BOOL_VALUE", "loaded")
        first = Config.cached(read_dotfiles=False, read_environ=True)
        kwargs: dict[str, Any] = {option_name: invalid, "env_dir": tmp_path / "missing"}

        with pytest.raises(TypeError) as exc_info:
            Config.cached(**kwargs)

        self._assert_option_error(exc_info, option_name, invalid)
        assert Config.cached(read_dotfiles=False, read_environ=True) is first

    @pytest.mark.parametrize(
        "option_name", ["override", "read_dotfiles", "read_environ", "load_local"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_cached_rejects_non_bool_options_with_a_dict_installed_override(
        self, option_name: str, invalid: Any
    ) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="x")

        override = Config.load_from_dict({"VALUE": "override"})
        with Config.cached_override(override):
            with pytest.raises(TypeError) as exc_info:
                Config.cached(**{option_name: invalid})

            self._assert_option_error(exc_info, option_name, invalid)
            assert Config.cached() is override

    @pytest.mark.parametrize(
        "option_name", ["override", "read_dotfiles", "read_environ", "load_local"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_cached_rejects_non_bool_options_before_evicting_an_expired_entry(
        self, clock: _FakeMonotonicClock, tmp_path: Path, option_name: str, invalid: Any
    ) -> None:
        class Config(DotEnvConfig):
            cached_ttl = 10.0
            value: str = Field(default="x")

        Config.cached()
        entry = Config.__dict__["_cached_entry"]
        clock.advance(10.0)
        kwargs: dict[str, Any] = {option_name: invalid, "env_dir": tmp_path / "missing"}

        with pytest.raises(TypeError) as exc_info:
            Config.cached(**kwargs)

        self._assert_option_error(exc_info, option_name, invalid)
        assert Config.__dict__["_cached_entry"] is entry
