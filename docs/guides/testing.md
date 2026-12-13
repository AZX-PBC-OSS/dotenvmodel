# Testing Configuration

Configuration tests should be hermetic: they must not depend on the developer's
shell, a repository `.env` file, or the order tests run in. Field values live
on each config object; only `cached()` adds process-wide state, with the scoped
override covered below. The same handful of seams make every test deterministic:

- `load_from_dict()` for a fixed set of values
- `cached_override()` for a scoped singleton replacement
- `is_cached()` / `peek_cached()` for reading cache state without loading
- `tmp_path` plus the `read_dotfiles` / `read_environ` knobs for the file cascade
- `load_field(..., environ=...)` to resolve one field against a fixed mapping,
  with no process-environment values as a value or `${VAR}` source
- `isolated_env()` to scrub the process environment and clear a config tree's
  caches for the duration of a block

## Unit tests with `load_from_dict()`

`load_from_dict()` is the deterministic constructor. It takes the values
explicitly, skips the environment and dotfile cascade as field-value sources,
and still coerces, validates, and runs `post_load()` exactly like `load()`:

```python
from dotenvmodel import DotEnvConfig, Field


class Settings(DotEnvConfig):
    database_url: str = Field()
    port: int = Field(default=8000, ge=1, le=65535)
    debug: bool = Field(default=False)


def test_settings_parse_the_expected_types() -> None:
    settings = Settings.load_from_dict(
        {
            "DATABASE_URL": "sqlite:///:memory:",
            "PORT": "9000",
            "DEBUG": "true",
        }
    )

    assert settings.port == 9000
    assert settings.debug is True
```

Keys may be written as the environment variable name (`"PORT"`, prefix
included) or as the Python field name (`"port"`); the env-var spelling is
checked first, so it wins when both are present. Pass `validate=False` when a
test needs to exercise parsing without constraints.

For a config with nested sections, key nested overrides by their emitted leaf
env var names (e.g., `"APP_OIDC_PORT"`). Dotted identities such as
`"oidc.port"` (as published in `describe()` output) are not accepted input
keys — they are silently ignored, as is a nested section's own env var (e.g.,
`"APP_OIDC"` as emitted by `recursive=False` describe output, a non-loadable
placeholder). A bare field name (`"port"`) resolves independently in the
parent and every nested section, so it can set the same field name in more
than one section.

A field default containing a `${VAR}` template still resolves against
`os.environ`, because that is the documented `load()` behavior for string
defaults. A test that must be hermetic around templates should use
`load(read_dotfiles=False, read_environ=False)` with the value supplied
another way.

!!! warning "Bare construction is not a loaded config"

    `Settings()` runs no `load()` and applies no field defaults — every field
    is `None` until a load path populates it. A test that constructs a config
    directly and asserts on a default is testing the metaclass, not your
    configuration:

    ```python
    assert Settings().port is None  # NOT 8000
    settings = Settings.load_from_dict({"DATABASE_URL": "sqlite:///:memory:"})
    assert settings.port == 8000
    ```

## Derived fixtures with `with_overrides()`

`with_overrides()` returns a new loaded config with only the named fields
changed, so a test that cares about one value does not restate the whole
schema:

```python
def test_worker_uses_the_configured_pool_size() -> None:
    settings = Settings.load_from_dict({"DATABASE_URL": "sqlite:///:memory:", "PORT": "9000"})

    small_pool = settings.with_overrides(port=9100)

    assert run_worker(small_pool).port == 9100
    assert settings.port == 9000  # the source instance is never mutated
```

The copy is built like a load, so an override is still coerced, validated, and
tracked in the copy's provenance (`small_pool.field_sources["port"] ==
"override"` and `small_pool.field_env_vars["port"] is None`). Only overridden
fields are processed: untouched fields keep the value and provenance entries
they already had, and their `after` hooks are not re-run. `post_load()` still
runs — bottom-up on the sections that changed, then on the root — so a derived
fixture carries the same cross-field normalisation the original load produced,
and you can keep the original value if you need the un-normalised one.

Keys are Python field names. A nested section is overridden with a nested
mapping, and only the keys you name change:

```python
class Database(DotEnvConfig):
    env_prefix = "APP_DB_"
    host: str = Field(default="localhost")
    port: int = Field(default=5432)


class Settings(DotEnvConfig):
    env_prefix = "APP_"
    retries: int = Field(default=3)
    db: Database = Field(default_factory=Database)


def test_retry_against_a_read_only_replica() -> None:
    master = Settings.load_from_dict({"APP_DB_HOST": "primary"})

    replica = master.with_overrides({"db": {"host": "replica"}})

    assert (replica.db.host, replica.db.port) == ("replica", 5432)
    assert (master.db.host, master.db.port) == ("primary", 5432)
```

The positional mapping is positional-only, so a field literally named
`validate` or `overrides` can be set through it; naming the same field both
positionally and as a keyword raises `TypeError`. `with_overrides()` reads no
dotfiles and takes no field values from the environment, so a test cannot
inherit an ambient value for a field it did not supply. A `${VAR}` reference
inside a *default* uses `os.environ` for a dict-loaded source, or the source
load's recorded `read_environ` policy; it never re-reads dotfiles. Calling it
on a bare, unloaded instance raises `RuntimeError`.

A bad override is reported the way `load()` reports a bad value. One invalid
value raises its specific `ValidationError` subclass; several invalid
overrides, whether across sibling fields, nested sections, an activated
optional section, or the `post_load()` hooks of the branches that changed, are
raised together as `MultipleValidationErrors` so one call lists every mistake
instead of hiding all but the first. A branch that failed does not run its
`post_load()`, while an unaffected sibling branch with overrides still runs its
hook and contributes any errors it reports. Nothing is written back either way,
so a test can try an invalid variant without restoring the original. Structural
mistakes already present at call time, such as an unknown field name, a
non-mapping value for a nested section, or an unusable existing target, raise
`TypeError` or `ValueError` before the copy is built. A leaf hook that later
deletes or replaces a targeted section fails at that target with the same
structural error. Neither kind appears inside `MultipleValidationErrors`.

Because the result is a normal loaded instance, it composes with the scoped
singleton override below — produce the variant with `with_overrides()` and
install it with `cached_override()`.

Declared fields and nested sections on the returned copy are independent of the
source, including mutable field containers. Non-schema custom attributes are
shared shallowly: unlike `reload()`'s discarded temporary staging clone, a
derived copy returned by `with_overrides()` remains live alongside the source
(both at the root and on any retained nested sections). Avoid attaching
resources owned by `__del__` or `weakref.finalize` to configs you derive via
`with_overrides()` — collecting either object can invoke the finalizer on the
shared resource while the other is still using it.

## Scoped singleton overrides

If the application calls `Settings.cached()`, a test that changes values must
control that singleton. `cached_override()` replaces it for the duration of a
`with` block and restores the previous state on exit — even when the block
raises — so it cannot leak into the next test:

```python
def test_startup_uses_the_test_database() -> None:
    test_settings = Settings.load_from_dict({"DATABASE_URL": "sqlite:///:memory:"})

    with Settings.cached_override(test_settings):
        assert Settings.cached() is test_settings
        run_startup()
    # The previous cached() state (or its absence) is restored here.
```

For blanket cache isolation across a test module, clear the cache before and
after each test in an autouse fixture instead:

```python
import pytest


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    Settings.reset_cached()
    yield
    Settings.reset_cached()
```

`reset_cached()` only affects the exact class it is called on; subclasses keep
their own caches.

A class that sets `cached_ttl` (see
[Expiring the cache](loading.md#expiring-the-cache)) refreshes its singleton
once that deadline passes, so a test must not assume a `cached()` instance
stays warm for its whole duration. `cached_override()` never expires while its
block is active, which keeps the override stable for the test. A test subclass
of the config can also declare `cached_ttl = None` so the singleton it exercises
never rotates mid-test. Never `sleep()` to reach an expiry deadline.

## Probing the cache without loading

`is_cached()` and `peek_cached()` inspect only the class's own cache entry.
They perform no environment or file I/O and never call `load()`, which makes
them safe in a pre-startup check that must fail closed without triggering a
load:

```python
def test_url_check_runs_against_the_loaded_settings() -> None:
    assert Settings.is_cached() is False

    with Settings.cached_override(
        Settings.load_from_dict({"DATABASE_URL": "postgresql://localhost/app"})
    ):
        loaded = Settings.peek_cached()
        assert loaded is not None
        assert loaded.database_url.startswith("postgresql://")
```

Both probes read the cache installed by `cached_override()`, and a subclass of
a cached class reports its own cold cache (`False` / `None`) until it has been
cached itself.

## Isolating the process environment and caches

`load()` reads the process environment twice: for field values, and for the six
behavior knobs (`ENV`, `DOTENV_DIR`, `DOTENV_OVERRIDE`, `DOTENV_READ_DOTFILES`,
`DOTENV_READ_ENVIRON`, `DOTENV_LOAD_LOCAL`). A test that exercises the real
cascade therefore inherits whatever the developer's shell, the CI runner, or a
previous test left behind — and a `cached()` instance from an earlier test can
outlive the inputs it was built from.

`isolated_env()` gives the test a clean slate and guarantees the previous state
comes back:

```python
from pathlib import Path

from dotenvmodel import DotEnvConfig, Field
from dotenvmodel.testing import isolated_env


class Settings(DotEnvConfig):
    env_prefix = "APP_"
    host: str = Field(default="localhost")


def test_dotfiles_are_read_inside_the_isolation(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("APP_HOST=base\n")
    (tmp_path / ".env.local").write_text("APP_HOST=local\n")

    with isolated_env(Settings, read_dotfiles=True, load_local=True, env_dir=tmp_path):
        settings = Settings.load(env="test")

    assert settings.host == "local"
```

Inside the block:

- every knob variable, the config's recursive field env vars (nested sections
  included), every `env_selector_var` in the passed config trees, and every
  variable starting with one of its recursive `env_prefix` values are removed.
  Prefixes match case-insensitively; exact names do too on Windows, whose
  process environment is case-insensitive;
- `DOTENV_READ_DOTFILES` is pinned to `"false"` when `read_dotfiles` is
  `False` (the default). With `read_dotfiles=True` the variable is left
  *absent*, so `load()` applies its own default (`True`) rather than a value
  the helper invented;
- `DOTENV_LOAD_LOCAL` is pinned to `"false"` by default, suppressing
  `.env.local` and `.env.{env}.local` even when `read_dotfiles=True`. Pass
  `load_local=True` to include them, or `load_local=None` to leave the
  variable absent so `load()` applies its own default (skipped when the
  resolved environment is `"test"`, included otherwise). `load_local` has no
  effect unless dotfile reading is enabled (`read_dotfiles=True`, or a caller
  passes `read_dotfiles=True` to `load()`);
- `env_dir` assigns `DOTENV_DIR`, so a load inside the block discovers its
  files there without passing `env_dir=` to every `load()` call (an explicit
  `load(env_dir=...)` still overrides `DOTENV_DIR`). It is independent of
  `read_dotfiles` — naming a directory never turns dotfile reading on. A `str`
  is installed verbatim, so `env_dir=""` sets an empty `DOTENV_DIR`, which
  `load()` treats like an unset one and resolves to the cwd;
- every section class in each config's tree has its `cached()` entry cleared
  (pass `reset_caches=False` to keep caches);
- `env={...}` values are installed last, so they win over all of the above
  (for example, `env={"DOTENV_LOAD_LOCAL": "true", "DOTENV_DIR": "/srv/app"}`
  overrides both the `load_local` and `env_dir` arguments). Pass only the
  explicit overrides the test requires — passing `os.environ` or a copy of the
  ambient environment reinstates scrubbed variables and knobs.

On exit — including when the block raises — `os.environ` is restored
differentially to its exact pre-entry keys and values, and every cleared cache
is restored to the instance it held before the block (or to cold). Nested
blocks and an enclosing fixture's environment therefore compose cleanly.

Invalid arguments are rejected before anything changes: the flags must be
`bool`, `load_local` must be a `bool` or `None`, `env_dir` must be a `Path` or
`str` (or `None`), every positional argument must be a concrete `DotEnvConfig`
subclass, and `env` must map `str` to `str`. Error messages name the type they
received, never the value.

Scrubbing removes the knob variables, the config classes' declared field/alias
names and every `env_selector_var` in the passed config trees, and every
variable sharing any of their recursive `env_prefix` values (including
variables no field reads). Prefixes match case-insensitively, so the block stays
hermetic for a variable whose case differs from the declared prefix: a strict
`extra_policy` and the unknown-variable scan fold the namespace, which makes
`app_port` part of an `APP_` config's namespace, so `isolated_env(AppConfig)`
removes it. Exact names follow the platform's case semantics, so a POSIX
`PATH` is not removed merely because an absolute alias is named `Path`. A
`${VAR}` reference to a variable outside
that scrub set still resolves against whatever remains in `os.environ`, so pass
those names through `env={...}` (or pin `read_environ=False` /
`interpolate_values=False` on the load) when the referenced variable must be
fixed too.

Pass no config classes to isolate only the knobs:

```python
with isolated_env():
    settings = Settings.load(env_dir=Path("config"))
```

The block mutates process-global state, so keep it in the test that owns the
values it sets rather than sharing it across threads.

`DOTENV_KNOB_VARS` is the complete set of knob variable names, for the rare
case that needs to scrub them by hand:

```python
import os

from dotenvmodel import DOTENV_KNOB_VARS

for name in DOTENV_KNOB_VARS:
    os.environ.pop(name, None)
```

## Cascade integration tests

When the behaviour under test *is* the cascade — file precedence, environment
name selection, interpolation — give the load a private directory and explicit
knobs instead of mutating the process environment:

```python
from pathlib import Path

import pytest

from dotenvmodel import DotEnvConfig, Field


class Settings(DotEnvConfig):
    env_prefix = "APP_"
    port: int = Field(default=8000)


def test_env_specific_file_beats_the_base_file(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("APP_PORT=8000\n")
    (tmp_path / ".env.test").write_text("APP_PORT=9000\n")

    settings = Settings.load(
        env="test",
        env_dir=tmp_path,
        read_dotfiles=True,
        read_environ=False,
        load_local=False,
    )

    assert settings.port == 9000
```

- `env_dir=tmp_path` keeps file discovery inside the test's own directory.
- `env="test"` selects `.env.test`; the example also pins `read_dotfiles=True`
  and `load_local=False` so ambient `DOTENV_*` knobs cannot change the fixture.
  Pass `load_local=True` when a test is about `.local` precedence.
- `read_environ=False` excludes the process environment as a value source, so
  an ambient `APP_PORT` cannot beat the fixture. The `ENV` / `DOTENV_*` knobs
  still resolve from the environment.
- `read_dotfiles=False` skips file discovery entirely when a test is only
  about environment variables and defaults.

Use `monkeypatch.setenv()` for process-environment values and
`monkeypatch.delenv(..., raising=False)` for absence. `monkeypatch` automatically
restores the previous environment when the test ends, so no manual snapshot is
needed. When ambient `APP_*` variables or a warm `cached()` instance would make
the load fragile, wrap it in `isolated_env(Settings, read_dotfiles=True)`
(above) instead of pinning every knob by hand.

For interpolation tests, write both keys into the same fixture file and let the
real parser resolve them — that exercises the same code path production uses:

```python
def test_value_interpolates_an_earlier_key(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("HOST=db.internal\nDSN=postgres://${HOST}/app\n")

    class Dsn(DotEnvConfig):
        dsn: str = Field(default="")

    loaded = Dsn.load(
        env="test",
        env_dir=tmp_path,
        read_dotfiles=True,
        read_environ=False,
        load_local=False,
    )
    assert loaded.dsn == "postgres://db.internal/app"
```

## Avoid these patterns

- **Global `os.environ` save/restore.** Hand-rolled snapshot/teardown is easy to
  get wrong and hides what a test actually depends on. Use `isolated_env()` when
  a test genuinely must control the process environment and caches; use
  `load_from_dict()` or `monkeypatch` when it only needs one value, and
  `tmp_path` for files.
- **Pydantic test idioms.** dotenvmodel is Pydantic-style, not Pydantic: there is
  no `BaseSettings`, `SettingsConfigDict`, or `model_config`, so there is nothing
  to patch there. Configure the load through the documented arguments and knobs.
- **Reading private state to assert behaviour.** Prefer a load result, a
  `describe()` output, a cache probe, or a caught `ValidationError` over poking
  at internals.

## See Also

- [Loading Configuration](loading.md) — the layer model and every behavior knob
- [Configuration Documentation](configuration-docs.md) — `describe()` and
  `generate_env_example()` for documentation tests
- [Validation](validation.md) — asserting on `ValidationError` and
  `ConstraintViolationError`
- [Error Handling](error-handling.md) — the exception hierarchy
