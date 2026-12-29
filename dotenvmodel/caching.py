"""Cached singleton-instance machinery for DotEnvConfig subclasses.

Provides the internal implementation behind ``DotEnvConfig.cached()``,
``DotEnvConfig.reset_cached()``, ``DotEnvConfig.cached_override()``,
``DotEnvConfig.is_cached()``, and ``DotEnvConfig.peek_cached()``, plus the
bulk save/clear/restore pair ``begin_isolation`` / ``end_isolation`` that
``dotenvmodel.testing.isolated_env()`` uses to clear several classes' caches
at once.
The public API lives on ``DotEnvConfig`` itself as thin classmethod wrappers
that preserve concrete-subclass typing (``Self``); this module operates on
plain ``type[DotEnvConfig]`` / ``DotEnvConfig`` and is not part of the
package's public API.

The cached state is stored as a single private class attribute
(``_cached_entry``) on each config subclass's own ``__dict__`` — one frozen
``_CacheEntry`` record holding the instance and its expiry deadline —
rather than in a module-level registry. Keeping the whole record in one slot
lets lock-free readers observe a consistent snapshot: no reader can see the
instance from one cache generation and the expiry metadata from another.
This also ties the cache lifetime to the class object: when nothing else
references the class, the class and its cached instance become collectible
together.

Expiry:
    A subclass may set ``cached_ttl`` to a ``timedelta`` or a positive number
    of seconds; the instance then lives until that deadline, measured with
    ``time.monotonic`` (never the wall clock, which can jump). The probes
    ``is_cached()`` / ``peek_cached()`` treat an expired entry as a miss
    without mutating it; the next ``cached()`` call refreshes it.

Thread safety:
    A module-level ``threading.RLock`` guards the double-checked-locking
    initialization path and the save/restore operations in
    ``begin_override`` / ``end_override`` / ``begin_isolation`` /
    ``end_isolation``. A reentrant lock (not a plain
    ``Lock``) is required because the lock is held across ``cls.load()``:
    ``post_load()`` and field ``validator`` hooks may legitimately touch
    the cache for *other* classes, and a non-reentrant lock would
    self-deadlock that thread. With a single module-level lock no
    cross-thread circular wait is possible — only one thread holds the
    lock and the holder always proceeds — so same-thread nesting is the
    only reentrancy case, and the RLock permits it.

    Same-class operations from within that class's own in-flight load
    remain invalid: ``cached()`` cannot return an instance that does not
    exist yet (the nested call would see a cold or expired cache and recurse
    into ``load()`` without bound), and ``reset_cached()`` /
    ``cached_override()`` / an isolation snapshot would be silently
    overwritten when the in-flight load installs its instance. A
    ``threading.local`` set tracks classes currently loading on each
    thread; all four entry points raise ``RuntimeError`` in that case. A
    circular cross-class chain (A's hook loads B, B's hook loads A)
    collapses back onto the first class and is likewise reported as a
    same-class ``RuntimeError``.

    One residual hazard sits outside this design: the lock is held for
    the duration of a load, so a hook must not block on another thread
    (e.g. ``thread.join()``) that touches the cache — the joining thread
    holds the lock while the joined thread waits for it, deadlocking
    both.

    The introspection probes ``is_cached()`` / ``peek_cached()`` are
    deliberately lock-free: they are transient point-in-time observations
    (also ``True``/non-``None`` while a ``cached_override()`` block is
    active), not primitives for check-then-act synchronization.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import timedelta
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, cast

from dotenvmodel._constants import LOGGER_NAME

# resolve_load_params deliberately lives in loading (not config): config.py
# imports caching at runtime, so importing it from config here would be
# circular.
from dotenvmodel.loading import _require_optional_bool, resolve_load_params

if TYPE_CHECKING:
    from dotenvmodel.config import DotEnvConfig

logger = logging.getLogger(LOGGER_NAME)

_CACHED_ATTR = "_cached_entry"
_cache_lock = threading.RLock()
_loading_local = threading.local()
# The clock seam every TTL deadline is read from. Tests replace it to drive
# expiry deterministically, with no wall-clock sleeps and no sensitivity to
# system-clock jumps (the point of a monotonic source in the first place).
_monotonic: Callable[[], float] = time.monotonic


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    """One config class's cached state, replaced atomically as a whole.

    ``instance`` is the cached singleton; ``expires_at`` is a
    ``time.monotonic()`` deadline (``None`` = never expires). Storing both in
    one immutable record lets lock-free readers on ``cls.__dict__`` never
    observe torn state across a cache replacement.
    """

    instance: DotEnvConfig
    expires_at: float | None = None


def _is_expired(entry: _CacheEntry) -> bool:
    """Return whether *entry*'s deadline has passed.

    A record without a deadline never expires and is decided without reading
    the clock at all, so the default (``cached_ttl = None``) path pays nothing
    for a feature it does not use.
    """
    return entry.expires_at is not None and _monotonic() >= entry.expires_at


def _normalize_ttl(value: object, *, name: str) -> float | None:
    """Normalize a declared ``cached_ttl`` to seconds, or reject it.

    One implementation serves both boundaries that accept the setting — class
    creation (``ConfigMeta.__new__``) and cache population under
    ``_cache_lock`` — so a value accepted once cannot be judged differently on
    a later refresh.

    Args:
        value: The declared TTL: ``None`` (never expire), a ``timedelta``, or a
            positive, finite number of seconds.
        name: The dotted setting name quoted in error messages, such as
            ``"AppConfig.cached_ttl"``.

    Returns:
        The TTL in seconds, or ``None`` when cached instances never expire.

    Raises:
        TypeError: If *value* is a ``bool``, or a type other than ``None``,
            ``timedelta``, ``int``, or ``float``.
        ValueError: If *value* is not finite, not positive, or is an integer too
            large to represent as a float.
    """
    if value is None:
        return None
    # Checked before int: bool is an int subclass, and `cached_ttl = True` is a
    # typo for a duration rather than one second.
    if isinstance(value, bool):
        raise TypeError(
            f"{name} must be a positive number of seconds, a timedelta, or None, "
            f"got bool: {value!r}"
        )
    if isinstance(value, timedelta):
        seconds = value.total_seconds()
    elif isinstance(value, int | float):
        try:
            seconds = float(value)
        except OverflowError as exc:
            raise ValueError(f"{name} is too large to represent as seconds: {value!r}") from exc
    else:
        raise TypeError(
            f"{name} must be a positive number of seconds, a timedelta, or None, "
            f"got {type(value).__name__}: {value!r}"
        )
    if not isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{name} must be a positive, finite number of seconds, got {value!r}")
    return seconds


# Internal raw-entry primitives: the storage layer that owns the
# ``_CacheEntry`` slot. The live probes below (``get_cached`` / ``has_cached``)
# unwrap the record for callers that only care about the instance; locked
# save/clear/restore operations use these to preserve whole records.


def _get_raw_entry(cls: type[DotEnvConfig]) -> _CacheEntry | None:
    """Return *cls*'s own raw cache entry, or ``None`` when its cache is cold.

    Reads ``cls.__dict__`` (not ``getattr``) so that only an entry set directly
    on *cls* — not one inherited from a parent class via the MRO — counts.
    """
    return cast("_CacheEntry | None", cls.__dict__.get(_CACHED_ATTR))


def _has_raw_entry(cls: type[DotEnvConfig]) -> bool:
    """Return ``True`` if *cls* has its own cache entry in ``__dict__``."""
    return _CACHED_ATTR in cls.__dict__


def _set_raw_entry(cls: type[DotEnvConfig], entry: _CacheEntry) -> None:
    """Store *entry* as *cls*'s own cache entry.

    This is an unlocked primitive — callers are responsible for acquiring
    ``_cache_lock`` when thread-safety is required.
    """
    setattr(cls, _CACHED_ATTR, entry)


def _get_loading_set() -> set[type[DotEnvConfig]]:
    """Get or create this thread's set of classes currently loading via ``cached()``.

    Used to reject same-class cache operations issued from within that
    class's own in-flight load (see the module docstring's "Thread safety"
    section). Each thread gets its own independent set, so only same-thread
    reentrancy is detected (the only possible nesting case with a single
    module-level reentrant lock). Cross-thread contention is handled by
    ``_cache_lock``.
    """
    loading = cast("set[type[DotEnvConfig]] | None", getattr(_loading_local, "loading", None))
    if loading is None:
        loading = set()
        _loading_local.__dict__["loading"] = loading
    return loading


def get_cached(cls: type[DotEnvConfig]) -> DotEnvConfig | None:
    """Return *cls*'s own live cached instance, or ``None``.

    A record whose TTL deadline has passed is reported as a miss and left
    exactly where it is: this probe never mutates ``cls.__dict__``, so asking
    whether a refresh is due cannot race a concurrent reader. Eviction and
    refresh belong to :func:`acquire_cached`, under ``_cache_lock``.

    Only an entry set directly on *cls* — not one inherited from a parent class
    via the MRO — is considered a cache hit.
    """
    entry = _get_raw_entry(cls)
    if entry is None or _is_expired(entry):
        return None
    return entry.instance


def has_cached(cls: type[DotEnvConfig]) -> bool:
    """Return ``True`` if *cls* has its own live (unexpired) cache entry."""
    return get_cached(cls) is not None


def _reject_in_flight(cls: type[DotEnvConfig], operation: str, consequence: str) -> None:
    """Raise if *cls* is mid-load on this thread and an operation would overwrite that load.

    *operation* names the public entry point being refused and *consequence*
    carries its own advice, so each caller explains the specific damage in its
    own terms while sharing the one explanation of the hazard.
    """
    if cls in _get_loading_set():
        raise RuntimeError(
            f"{operation} called for {cls.__name__} from within that "
            f"class's own in-flight load (load() / post_load() / "
            f"validator): {consequence}"
        )


def clear_cached(cls: type[DotEnvConfig]) -> None:
    """Remove *cls*'s own cached instance entry if one exists.

    Safe to call when no entry is present (no-op). Acquires ``_cache_lock``
    internally.

    Raises:
        RuntimeError: If called for *cls* from within that class's own
            in-flight load (``load()`` / ``post_load()`` / field
            ``validator`` on this thread): the load installs its instance
            when it completes, which would silently undo this reset.
            Cross-class calls (e.g. one class's hook resetting another
            class) are permitted.
    """
    _reject_in_flight(
        cls,
        "reset_cached()",
        "the load installs its instance when it completes, which would "
        "silently undo this reset. Call reset_cached() after the load "
        "finishes instead.",
    )
    with _cache_lock:
        if _has_raw_entry(cls):
            delattr(cls, _CACHED_ATTR)


def acquire_cached(
    cls: type[DotEnvConfig],
    env: str | None,
    override: bool | None,
    env_dir: Path | str | None,
    read_dotfiles: bool | None,
    read_environ: bool | None,
    load_local: bool | None,
) -> DotEnvConfig:
    """Return the cached instance for *cls*, loading when cold or expired.

    Implements double-checked locking: a lock-free fast path reads the live
    cache entry; if one is present, its instance is returned immediately (with
    a warning if the caller's arguments resolve differently from the parameters
    the cached instance holds). If the cache is cold or its deadline has
    passed, a module-level lock is acquired and the live read is repeated — a
    waiter that arrives while another thread is refreshing receives that
    thread's instance instead of loading again.

    ``cls.cached_ttl`` bounds the instance's lifetime. A non-``None`` TTL is
    normalized and stamped on the entry as a ``_monotonic()`` deadline measured
    from when ``cls.load()`` returned, so time spent loading never counts
    against the configured lifetime. When the deadline passes, the next
    ``cached()`` call refreshes: the expired record is evicted under the lock
    *before* loading, so a failing refresh propagates its error and leaves no
    dead instance pinned for later callers.

    Reentrant calls for the same class from within that class's own
    ``load()`` / ``post_load()`` / field ``validator`` hooks are detected
    via a thread-local loading set and raise ``RuntimeError``: the internal
    lock is reentrant, so the nested call would not deadlock — it would see
    a cold (or expired) cache and recurse into ``load()`` without bound.
    Nested calls for *other* classes from those hooks proceed normally.

    Args:
        cls: The config class to cache for.
        env: Environment name (used when populating a cold or expired cache).
        override: Whether dotfiles beat the process env (used when populating
            a cold or expired cache).
        env_dir: Custom .env directory (used when populating a cold or expired
            cache).
        read_dotfiles: Whether to read dotfiles at all (used when populating a
            cold or expired cache).
        read_environ: Whether to read the process environment as a value
            source (used when populating a cold or expired cache).
        load_local: Whether to include ``.local`` files (used when populating
            a cold or expired cache).

    Returns:
        The cached ``DotEnvConfig`` instance.

    Raises:
        RuntimeError: If ``cached()`` is called reentrantly for *cls* from
            within that class's own load path (including via a circular
            cross-class hook chain that collapses back onto *cls*).
        TypeError: If ``cls.cached_ttl`` is not ``None``, a ``timedelta``, or a
            number of seconds.
        ValueError: Propagated from the population-path ``cls.load()`` call: an
            invalid resolved environment name, or a strict ``extra_policy``
            with no prefix scope when the default ``extra_policy_scope="all"``
            scans the process environment (neither a non-empty root
            ``env_prefix``, nor an empty-prefix root container with at least
            one prefixed nested section where every leaf sits under a prefixed
            section or declares a non-empty ``alias``). The live-cache path
            never raises it. Also raised if ``cls.cached_ttl`` is not finite
            or not positive.
    """
    _require_optional_bool(override, "override")
    _require_optional_bool(read_dotfiles, "read_dotfiles")
    _require_optional_bool(read_environ, "read_environ")
    _require_optional_bool(load_local, "load_local")
    cached = get_cached(cls)
    if cached is not None:
        # An instance installed via cached_override() that never went through
        # an environment load (load_from_dict(), bare construction) has no
        # recorded parameters to disagree with — loaded_with() would raise,
        # and there is nothing to compare, so it is returned unjudged.
        if cached._load_params is not None:
            # Warn on DISAGREEMENT, not on non-default arguments. The caller's
            # arguments are resolved through the same tier model the cache was
            # built with first, so an accessor that consistently asks for what
            # it already got (however it spells it) stays silent; a warning
            # that fires on correct usage is one readers learn to filter out.
            # A caller whose *resolved* request differs from what the cache
            # holds is the real bug this catches, and it still fires.
            #
            # Compared against the INSTANCE's own record of how it was loaded —
            # the same fields `reload()` reuses — rather than a second copy
            # kept beside the cache. One source of truth, and self-correcting:
            # `reload(env="prod")` updates them, so a later `cached()` is
            # judged against what the cached object actually holds now, not
            # against whatever populated it originally.
            #
            # Both tuples in the message are tier-RESOLVED configuration —
            # this call's resolved request vs. the cache's recorded
            # LoadParams — never the caller's raw arguments, which are not
            # observable here (the same resolved request can be spelled many
            # ways: explicit argument, env var, or default).
            #
            # Resolution failure is swallowed, not raised: the warm path
            # ignores arguments by contract (see the docstring), so when
            # they cannot even be resolved — the process cwd was deleted, a
            # stray ambient ENV is invalid — there is nothing to judge and
            # the cached instance is returned silently.
            #
            # The handler wraps ONLY the resolution. Extending it over the
            # comparison and the logger.warning() call below would swallow a
            # failure in the reporting itself, erasing the diagnostic at the
            # one moment it was about to be emitted.
            try:
                requested = resolve_load_params(
                    env,
                    # Same class-level selector the cold path's load() uses:
                    # without it a selector-resolved cache would be compared
                    # against an ENV-tier request and warn spuriously.
                    env_selector_var=cls.env_selector_var,
                    override=override,
                    env_dir=env_dir,
                    read_dotfiles=read_dotfiles,
                    read_environ=read_environ,
                    load_local=load_local,
                )
            except (OSError, ValueError):
                logger.debug(
                    "cached() called on %s: arguments could not be resolved for the "
                    "disagreement check; they are ignored on the warm path either way.",
                    cls.__name__,
                    exc_info=True,
                )
                return cached

            loaded = cached.loaded_with()
            if requested != loaded:
                # The format string and its arguments list the same fields on
                # both sides in the same order (env, override, env_dir,
                # read_dotfiles, read_environ, load_local) — 12 positional
                # values plus the class name. A mismatch between the two
                # raises TypeError exactly when a disagreement fires, which
                # is the one moment this warning exists for; keep all three
                # sites (format, requested args, loaded args) in sync.
                logger.warning(
                    "cached() called on %s: this call's resolved configuration "
                    "(env=%r, override=%r, env_dir=%r, read_dotfiles=%r, "
                    "read_environ=%r, load_local=%r) differs from the "
                    "LoadParams recorded on the cached instance "
                    "(env=%r, override=%r, env_dir=%r, read_dotfiles=%r, "
                    "read_environ=%r, load_local=%r); arguments were ignored "
                    "and the cached instance was returned.",
                    cls.__name__,
                    requested.env,
                    requested.override,
                    requested.env_dir,
                    requested.read_dotfiles,
                    requested.read_environ,
                    requested.load_local,
                    loaded.env,
                    loaded.override,
                    loaded.env_dir,
                    loaded.read_dotfiles,
                    loaded.read_environ,
                    loaded.load_local,
                )
        return cached

    loading = _get_loading_set()
    if cls in loading:
        raise RuntimeError(
            f"Reentrant cached() call detected for {cls.__name__}: "
            f"cached() was called for this class while its cached() load "
            f"or expired refresh is still in flight (inside load() / "
            f"post_load() / validator). The replacement instance cannot be "
            f"published until that load completes, and the internal lock is "
            f"reentrant, so the nested call would recurse into load() "
            f"without bound. If a hook needs the instance mid-load, call "
            f"cls.load() directly or use 'self' instead."
        )

    try:
        # add() lives inside the try so a (vanishingly unlikely) async
        # exception between add and try-entry cannot strand cls in this
        # thread's loading set; discard() on a never-added class is a no-op.
        loading.add(cls)
        with _cache_lock:
            cached = get_cached(cls)
            if cached is not None:
                return cached

            # get_cached() has already filtered live entries, so any raw entry
            # still in __dict__ here is expired. Evict it before loading: a
            # refresh that raises must not leave a dead instance pinned where
            # peek_cached() and the next cached() call can reach it.
            if _has_raw_entry(cls):
                delattr(cls, _CACHED_ATTR)
                # A singleton that quietly reloads on a timer is otherwise
                # invisible; this is the line to look for when "why did the
                # config change at 3am" has no deploy behind it.
                logger.debug(
                    "cached(): refreshing the expired %s singleton (its cached_ttl deadline passed).",
                    cls.__name__,
                )

            # Re-validated under the lock, not just at class creation, because
            # cached_ttl is ordinary class state: a later assignment on the
            # class must fail here rather than produce a nonsensical deadline.
            ttl_seconds = _normalize_ttl(cls.cached_ttl, name=f"{cls.__name__}.cached_ttl")

            instance = cls.load(
                env=env,
                override=override,
                env_dir=env_dir,
                read_dotfiles=read_dotfiles,
                read_environ=read_environ,
                load_local=load_local,
            )
            # Anchored after load() returns: the configured lifetime is time
            # the instance is usable, not time spent producing it.
            expires_at = None if ttl_seconds is None else _monotonic() + ttl_seconds
            _set_raw_entry(cls, _CacheEntry(instance=instance, expires_at=expires_at))
            return instance
    finally:
        loading.discard(cls)


def begin_override(
    cls: type[DotEnvConfig],
    instance: DotEnvConfig,
) -> tuple[bool, _CacheEntry | None]:
    """Save the current cached state on *cls* and install *instance* as the override.

    Returns ``(had_cached, previous)`` so the caller can restore the exact
    pre-override state via :func:`end_override`. The saved record is the
    whole raw ``_CacheEntry`` (or the cold-cache ``None``), not just an
    instance. The installed override carries no deadline: a
    ``cached_override()`` block never expires mid-block, and exiting it
    restores the prior record untouched, so an entry that was already expired
    when the block began stays expired instead of being rejuvenated.
    Acquires ``_cache_lock`` internally.

    Raises:
        RuntimeError: If called for *cls* from within that class's own
            in-flight load (``load()`` / ``post_load()`` / field
            ``validator`` on this thread): the load installs its instance
            when it completes, which would silently discard the override.
            Cross-class calls (e.g. one class's hook overriding another
            class) are permitted.
    """
    _reject_in_flight(
        cls,
        "cached_override()",
        "the load installs its instance when it completes, which would "
        "silently discard the override. Enter the override after the load "
        "finishes instead.",
    )
    with _cache_lock:
        had_cached = _has_raw_entry(cls)
        previous = _get_raw_entry(cls)
        _set_raw_entry(cls, _CacheEntry(instance=instance, expires_at=None))
    return had_cached, previous


def end_override(
    cls: type[DotEnvConfig],
    had_cached: bool,
    previous: _CacheEntry | None,
) -> None:
    """Restore the cached state saved by :func:`begin_override`.

    If *had_cached* is ``True``, the whole raw entry *previous* is restored.
    If *had_cached* is ``False`` and *cls* now has its own entry (e.g. a
    concurrent ``cached()`` call set one), the entry is removed. Acquires
    ``_cache_lock`` internally.

    No same-class loading guard here by design: via ``cached_override()`` this
    only runs after a successful :func:`begin_override`, which already
    rejected entry while *cls* was loading on this thread.
    """
    with _cache_lock:
        if had_cached:
            _set_raw_entry(cls, cast("_CacheEntry", previous))
        elif _has_raw_entry(cls):
            delattr(cls, _CACHED_ATTR)


# One class's pre-isolation cache: the raw ``_CacheEntry`` it held, or
# ``None`` when its cache was cold. Pairing the class with the entry lets
# :func:`end_isolation` reproduce the exact earlier state, including
# "was cold", from one value.
type CachedEntry = tuple[type[DotEnvConfig], _CacheEntry | None]


def begin_isolation(classes: Iterable[type[DotEnvConfig]]) -> tuple[CachedEntry, ...]:
    """Snapshot *classes*' cached instances and clear them for a scoped isolation.

    Returns the entries :func:`end_isolation` restores. Every class is
    checked for an in-flight load on this thread before any cache is touched,
    so a rejected call leaves all of them exactly as they were. Acquires
    ``_cache_lock`` around the snapshot and the clear, so no concurrent
    ``cached()`` call can install an instance between the two.

    Args:
        classes: The classes to isolate, in any order and possibly with
            duplicates. Each class's own ``__dict__`` entry is snapshotted;
            an inherited entry is not a cache hit (see :func:`get_cached`).

    Returns:
        One ``(cls, previous)`` entry per distinct class, in first-seen order.
        ``previous`` is the raw ``_CacheEntry`` that was present, or ``None``
        when the cache was cold.

    Raises:
        RuntimeError: If called for any of *classes* from within that class's
            own in-flight load (``load()`` / ``post_load()`` / field
            ``validator`` on this thread): the load installs its instance when
            it completes, which would silently discard the isolation.
            Cross-class calls are permitted.
    """
    wanted = tuple(dict.fromkeys(classes))
    for cls in wanted:
        _reject_in_flight(
            cls,
            "isolated_env()",
            "the load installs its instance when it completes, which would "
            "silently discard the isolation. Enter isolated_env() after the "
            "load finishes instead.",
        )
    with _cache_lock:
        entries: tuple[CachedEntry, ...] = tuple((cls, _get_raw_entry(cls)) for cls in wanted)
        for cls in wanted:
            if _has_raw_entry(cls):
                delattr(cls, _CACHED_ATTR)
    return entries


def end_isolation(entries: Iterable[CachedEntry]) -> None:
    """Restore exactly the cache state :func:`begin_isolation` snapshotted.

    A class that held an instance gets the same instance back; a class that
    was cold loses any entry populated during the isolation. Acquires
    ``_cache_lock`` internally.

    No same-class loading guard here by design: via ``isolated_env()`` this
    only runs after a successful :func:`begin_isolation`, which already
    rejected entry while any of *entries* was loading on this thread.

    Args:
        entries: The value returned by :func:`begin_isolation`.
    """
    with _cache_lock:
        for cls, previous in entries:
            if previous is None:
                if _has_raw_entry(cls):
                    delattr(cls, _CACHED_ATTR)
            else:
                _set_raw_entry(cls, previous)
