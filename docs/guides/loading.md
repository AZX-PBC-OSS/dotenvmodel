# Loading Configuration

dotenvmodel provides flexible configuration loading from environment variables and `.env` files with Node.js-style cascading. This guide covers all loading methods and their parameters.

## Resolution Order

`load()` resolves each field across three layers, without ever mutating `os.environ`:

1. **Process environment** — real environment variables
2. **Merged dotfile cascade** — the `.env` files, merged with later files winning
3. **Field default** — the `Field(default=...)` value

By default (`override=False`), the process environment wins: a real `DATABASE_URL` beats whatever the `.env` files say. With `override=True` (or `DOTENV_OVERRIDE=true`), the merged dotfile layer wins instead. The first layer can also be turned off entirely — `read_environ=False` (or `DOTENV_READ_ENVIRON=false`) removes the process environment from the lookup (see [The `read_environ` Parameter](#the-read_environ-parameter)).

| Mode | Lookup order |
|------|--------------|
| `override=False` (default) | process env → dotfiles → field default |
| `override=True` | dotfiles → process env → field default |
| `read_environ=False` | dotfiles → field default |

The `.env` cascade is merged once per load (later, more specific files win within the file layer), and the override policy is applied once against the whole merged layer — the same model Vite and Next.js use.

Precedence is **presence-based**: if a key is present in the winning layer — even with an empty value (`KEY=`) — it masks the losing layer rather than falling through to it. For non-`Optional` scalar fields (such as `int`, `bool`, or `UUID`), that empty winning value then falls back to the field default, or raises `MissingFieldError` if the field is required; an explicitly required `Optional[T]` (`Field(...)`, `Required`, or bare `...`) likewise raises `MissingFieldError` on an empty value (or on whitespace normalized to empty for a non-string scalar) instead of resolving `None` (see [Empty vs missing values](validation.md)).

A field can declare several aliases — `Field(alias=["NEW_API_KEY", "OLD_API_KEY"])` — to rename an environment variable without downtime (see [Fallback aliases](fields.md#fallback-aliases)). Layer priority is settled before alias priority: every alias is tried in the higher-priority layer, in declaration order, before the lower layer is consulted. A committed `.env` value for the fallback alias therefore never outranks a primary alias set in the process environment, and `override=True` flips that for alias lookups exactly as it does for every other key. Presence still stops the search, so an explicit `""` for an earlier alias or in a higher layer masks the aliases and layers after it.

### Conditional Sections

A nested section declared `Nested | None` (or `Optional[Nested]`) is loaded only when at least one of its leaves resolves a usable value — by the same resolution order above, and through every one of the leaf's aliases:

```python
class Metrics(DotEnvConfig):
    env_prefix = "METRICS_"
    endpoint: str = Field()
    interval_seconds: int = Field(default=60)


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    metrics: Metrics | None = Field(default=None)
```

- A leaf value that is missing, an explicit empty value, or whitespace-only for a type where the loader treats whitespace as unset (non-string scalars such as `int` or `bool`, and defaulted non-`Optional` `Literal`/`Enum` leaves that match no declared member) leaves the section off. Unmatched whitespace on a required or `Optional` `Literal`/`Enum` leaf instead activates the section so `TypeCoercionError` surfaces identically to a plain section. Because precedence is presence-based, `METRICS_INTERVAL_SECONDS=""` in the process environment suppresses a `.env` value and keeps the section off under `override=False`.
- The section's own env var (`APP_METRICS`) is never read — a section is not a value.
- An inactive section resolves to `None`, or to the field's declared `default` / `default_factory`. A `default_factory` that only constructs the section is hydrated with the section's own defaults rather than left as an empty instance.
- An active section is a full load: required leaves, constraints, validators, inherited policies, and `post_load()` all run, and `reload()` switches between `None` and a loaded section as the environment changes.

`Field(...)`, `Required`, or bare `...` on an optional section means “must be populated”: with no leaf value the load raises `MissingFieldError` (whereas `Field()` with no arguments defaults to `None`). A union mixing a section with any other non-`None` type (for example `Metrics | dict`) is rejected with a `TypeError`.

!!! info "`load()` never mutates `os.environ`"

    Loading is a pure read: dotfile values resolve inside the config instance only and are never injected into the process environment. If another part of your process needs the values in `os.environ` (a library that reads the environment directly, for example), inject them yourself with the reader's explicit opt-in export:

    ```python
    from dotenvmodel import read_env_files

    layer = read_env_files(env="dev")
    layer.export_to_environ()  # existing keys win
    layer.export_to_environ(override=True)  # dotfile values win
    ```

    Caution: `override=True` **overwrites** existing keys — the file values clobber the real environment. Without it, a key already present (even as `""`) is preserved. The method returns the names actually written, never the values; see [Exporting to the Process Environment](#exporting-to-the-process-environment).

    With python-dotenv, under your own precedence policy:

    ```python
    from dotenv import load_dotenv

    load_dotenv("/app/config/.env", override=True)
    ```

## Layered Overrides

`load()` takes an `overrides` mapping that is layered **above** the environment cascade and the field defaults, without mutating `os.environ`:

```python
config = AppConfig.load(overrides={"debug": True, "db": {"port": 5433}})
```

Precedence becomes `overrides > process environment / .env cascade > field default`, whatever `override` and `read_environ` resolve to. Keys are **Python field names** — never environment variable names, and never dotted paths. A nested section takes a nested mapping, and only the fields it names are overridden, so its siblings keep resolving from the cascade with their own provenance; an optional nested section (`Nested | None`) is activated by a mapping override even when no environment variables are set, or explicitly deactivated to `None` with `{"section": None}` (whereas `None` on a non-optional section raises `TypeError`):

```python
class Database(DotEnvConfig):
    env_prefix = "APP_DB_"
    host: str = Field(default="localhost")
    port: int = Field(default=5432)


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    db: Database = Field(default_factory=Database)


config = AppConfig.load(overrides={"db": {"port": 5433}})
assert config.db.port == 5433
assert dict(config.db.field_sources) == {"host": "default", "port": "override"}
```

An override value is either an exact `str` — which takes the full raw-string pipeline (`mode="before"` hooks, strip, URL unquoting, coercion, the blank-value default fallback, constraints, and `mode="after"` hooks) — or an already-typed value adopted strictly: `SecretStr` and DSN values stay wrapped, `bool` never satisfies an `int` field, `None` needs an `Optional` field, and collections are copied element by element. This is the same value contract [`with_overrides()`](testing.md#derived-fixtures-with-with_overrides) documents. A blank value that falls back to a `${VAR}` string default resolves it against the same layer this load read, exactly as a load without the override would.

The override tree is validated **before any dotfile is read**, so an unknown key, a dotted path such as `"db.port"`, or a non-mapping section raises `ValueError` / `TypeError` even when `env_dir` does not exist. Overrides are a property of `load()` and `reload()` only: `load_from_dict()`, `cached()`, and `LoadParams` take no `overrides` argument.

## Inspecting Load State and Provenance

Every instance exposes read-only load state, so callers — and `post_load()` hooks — can tell what was loaded without re-deriving precedence:

- `loaded_with()` reports the resolved `LoadParams` of the load in progress (inside `post_load()`) or of the most recent one, so a hook or a cache accessor reads exactly how this instance was loaded. A section loaded with its root reports the same record as the root, and a `load_from_dict()` instance has none: calling it there raises `RuntimeError`.
- `is_loaded` — `False` on a bare `Cls()`, `True` after `load()`, `load_from_dict()`, a successful `reload()`, or `with_overrides()`. A loaded nested section reports its own `True`.
- `field_sources` — a read-only `Mapping[str, FieldSource]` from each direct leaf field to the layer that supplied its value: `"environ"` (the process environment), `"dotenv"` (the merged `.env` cascade), `"dict"` (`load_from_dict()`), `"override"` (an explicit override), or `"default"` (the field's own default or `default_factory` produced the value, including a blank external value that fell back to it).
- `field_env_vars`: a read-only `Mapping[str, str | None]` with exactly the same keys, reporting the environment variable name that supplied each field: the matched alias in the winning layer, or `None` when no environment variable name did. That covers `"default"`, `"override"`, and a `load_from_dict()` value matched by the bare Python field name rather than one of the field's aliases. A field declaring `Field(alias=("NEW_KEY", "LEGACY_KEY"))` therefore reports which of the two names won, which is what deprecation logs and migration telemetry need.
- `fields_set` — a `frozenset` of the leaf fields an external source supplied: exactly the fields in `field_sources` whose source is not `"default"`.

```python
import os

from dotenvmodel import DotEnvConfig, Field


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    port: int = Field(default=8000)
    api_key: str = Field(default="dev-key", alias=("APP_API_KEY", "LEGACY_API_KEY"))


config = AppConfig.load(read_dotfiles=False)  # no APP_PORT in the environment
assert config.is_loaded is True
assert dict(config.field_sources) == {"port": "default", "api_key": "default"}
assert dict(config.field_env_vars) == {"port": None, "api_key": None}
assert config.fields_set == frozenset()

os.environ["APP_PORT"] = "9000"
os.environ["LEGACY_API_KEY"] = "configured"
config.reload()
assert dict(config.field_sources) == {"port": "environ", "api_key": "environ"}
assert dict(config.field_env_vars) == {"port": "APP_PORT", "api_key": "LEGACY_API_KEY"}
assert config.fields_set == frozenset({"port", "api_key"})
```

The maps are **leaf-local**: only this instance's own fields appear. A nested section container field is never listed on its parent; the section is a loaded instance and publishes its own `field_sources`, `field_env_vars`, and `fields_set`. All views are read-only: item assignment on either mapping raises `TypeError`, and `fields_set` is a `frozenset`. `field_env_vars` is built alongside `field_sources` with the same keys, while `fields_set` is derived from `field_sources`, so none of them can disagree. `reload()` commits them atomically with the values: a failed reload leaves the previous mappings untouched. Provenance records the incoming load or override layer and does not track subsequent in-place attribute mutations inside `post_load()` or later code. Plain config instances (bare or loaded, nested sections included) survive `pickle.dumps()` / `pickle.loads()` with their provenance intact. Only environment variable names or `None` are stored, never field values, so the map is safe to log.

`FieldSource` is exported from `dotenvmodel` for annotating that provenance:

```python
from dotenvmodel import FieldSource


def provenance(config: AppConfig) -> dict[str, FieldSource]:
    return dict(config.field_sources)
```

## .env File Cascading

When you call `load()`, dotenvmodel automatically reads `.env` files in a cascading order. Later files override earlier ones, giving you layered configuration from shared base values to local overrides.

!!! info "Cascade Order"

    Files are loaded in the following order (later files override earlier ones):

    1. **`.env`** — Base configuration (usually gitignored)
    2. **`.env.local`** — Local base overrides (gitignored, never committed)
    3. **`.env.{env}`** — Environment-specific (committed to repo)
    4. **`.env.{env}.local`** — Local environment overrides (gitignored, never committed)

### Practical Example

```bash
# .env (base - usually gitignored)
DATABASE_URL=postgresql://localhost/myapp
REDIS_URL=redis://localhost:6379
DEBUG=false

# .env.local (local base overrides - gitignored)
DATABASE_URL=postgresql://localhost/myapp_local

# .env.dev (development - committed to repo)
DEBUG=true
LOG_LEVEL=DEBUG

# .env.dev.local (local dev overrides - gitignored)
ENABLE_PROFILING=true
API_KEY=dev-key-local-override
```

When you load with `env="dev"`:

```python
config = AppConfig.load(env="dev")
# Loads in order: .env -> .env.local -> .env.dev -> .env.dev.local
# Final DATABASE_URL: postgresql://localhost/myapp_local (from .env.local)
# Final DEBUG: true (from .env.dev)
# Final ENABLE_PROFILING: true (from .env.dev.local)
```

!!! tip "Committing .env files"

    - **Commit**: `.env.{env}` files (e.g., `.env.dev`, `.env.prod`) — shared defaults
    - **Gitignore**: `.env`, `.env.local`, `.env.{env}.local` — contain secrets and local overrides

### Duplicate Key Warnings

A key assigned more than once inside the same file is usually an accident: the later assignment silently wins, so the earlier value is dead. dotenvmodel reports it at load time with one `WARNING` per duplicated key per file:

```text
Duplicate key 'CACHE_ENABLED' in /app/.env (lines 2, 14): the later definition wins. Remove the duplicate entry.
```

Only the key name, the file, and the 1-based line numbers are logged — never either value, which may be a secret. A key defined three or more times still produces a single warning listing all of its lines.

Only a repeat inside one file is reported. A later file overriding an earlier one (`.env.local` over `.env`) is normal cascading and stays silent. Bare keys (`KEY` with no `=`), comments, and malformed lines are not assignments and cannot be duplicates; `export KEY=value` counts as an assignment like `KEY=value`.

### Variable Interpolation

`${VAR}` references inside `.env` values — and inside string field defaults — resolve through one implementation and one reference syntax; the two paths differ in what a reference can see:

1. **File values resolve progressively, in merged-key order** — a reference in a file value sees the keys defined earlier in the merged cascade, with their already-resolved values, over the process environment; a forward or self reference — to a key defined later in the merged order, or after it in the same file — sees only the process environment (python-dotenv semantics). Merged-key order follows first definition across the cascade, so a later file can still build on an earlier file's value (`.env` defines `HOST`, `.env.local` uses `${HOST}`)
2. **String defaults resolve against the fully merged cascade** — every key in the merged dotfile layer is visible to every reference in a default, over the process environment as the fallback
3. Unresolved references become `""` (python-dotenv semantics: `${VAR}` and `${VAR:-default}` are supported; `$VAR` shorthand is not interpolated)

To keep a literal `${...}` — a filesystem path or password that happens to contain template syntax — double the brace that opens the reference:

```bash
# .env
LITERAL_PATH=/srv/${{HOST}/data   # loads as /srv/${HOST}/data, no lookup
```

`${{X}` is the literal `${X}`, and an unclosed `${{` is a literal `${`. This choice leaves `$${X}` (a literal `$` followed by a reference) working: it still resolves to `$` plus the value. Dollars not followed by `{` are never touched, so `pa$$word` survives unchanged. Generated `.env.example` files use this escape for `Path` defaults containing `${`, so an uncommented example loads back unchanged.

!!! warning "`${{` is not portable"

    The `${{` escape is a dotenvmodel-specific extension: python-dotenv and other dotenv readers have no escape form, so they will not decode it — python-dotenv mangles `/srv/${{HOST}/data` into `/srv//data`. A `.env` file relying on the escape is not portable to other dotenv tooling.

File values resolve once, after the whole cascade is merged:

```bash
# .env
HOST=db.internal

# .env.local
DATABASE_URL=postgres://${HOST}/app   # resolves to postgres://db.internal/app
```

Interpolation is independent of `override`: references resolve while the file layer is built, before the per-field precedence policy is applied — so `URL=http://${HOST}` from a file always interpolates against the file layer's `HOST`, even when the process environment wins the `HOST` field lookup itself.

#### String Defaults Are Templates

A literal string default — `Field(default="${BASE_URL}/api")` or a bare class attribute (`api_url: str = "${BASE_URL}/api"`) — is a template too. When no layer provides the field's value, the default's references resolve at load time against the fully merged dotfile cascade over the process environment — every merged key is visible to every reference, with no merged-key ordering restriction (unlike file values, which resolve progressively) — and against the process environment alone when no dotfiles are read (`read_dotfiles=False`, or a `load_from_dict()` call). References resolve against dotfile values and environment variables, never against other fields' values or defaults. A reference names an absolute environment variable: `env_prefix` and `alias` govern the field's own lookup, never a reference inside the default — `${HOST}` on a class with `env_prefix = "APP_"` resolves `HOST`, while `${APP_HOST}` resolves `APP_HOST`. A `default_factory` result is built programmatically and is never interpolated.

```python
class AppConfig(DotEnvConfig):
    api_url: str = Field(default="${BASE_URL}/api")


# With BASE_URL=https://api.example.com in .env or the environment:
config = AppConfig.load(env="dev")
config.api_url  # "https://api.example.com/api"
```

Resolution re-runs on every `load()` / `reload()`, so a default picks up a changed environment. The resolved value then flows through the normal default machinery unchanged — a `str` default for a non-`str` field type is still coerced and validated (e.g. `"a,${REGION}"` for a `list[str]` field interpolates, then splits), and a `SecretStr` default stays masked in `repr` and errors.

#### Opting Out of Interpolation

Some values are opaque: a token, password, or JSON blob that happens to contain `$` or `${...}` text. Interpolating those corrupts them. `interpolate=False` on a field — or `interpolate_values = False` on the class — suppresses **both** the dotfile `${VAR}` pass for that field and the template resolution of its literal string default, keeping `python-dotenv`'s parsed value uninterpolated:

```python
class AppConfig(DotEnvConfig):
    # ${...} in the .env value or the default stays literal
    signing_key: SecretStr = Field(interpolate=False)
```

The class setting reaches the section that declares it and every nested config section below it that does not declare its own, so opting a subtree out needs one declaration at its root.

!!! warning "Upgrading to 1.7: nested section policy inheritance"

    Starting in 1.7, nested `DotEnvConfig` sections inherit the enclosing class's `strip_strings`, `url_unquote_secrets`, and `interpolate_values` settings unless overridden on the nested class (or an intermediate base/mixin) or per field. Previously, nested sections always used `DotEnvConfig`'s own defaults regardless of the parent class. If an enclosing config sets `strip_strings = True`, `url_unquote_secrets = False`, or `interpolate_values = False` and a nested section depended on the previous standalone defaults, pin the nested class explicitly (`strip_strings = False`, `url_unquote_secrets = True`, `interpolate_values = True`) or opt out per field (`Field(strip=False)`, `Field(url_unquote=True)`, `Field(interpolate=True)`).

Fidelity starts from `python-dotenv`'s parsed value: `.env` quotes, escape sequences, `export` prefixes, and inline comments are still processed by `python-dotenv` before dotenvmodel sees the value, so quote values where dotenv syntax would otherwise consume comments or escapes (for example, `'pass #word'` or `'a\nb'`). Stripping is also independent of `interpolate=False` — set `Field(strip=False)` when leading or trailing whitespace is significant, including when `strip_strings = True` is enabled on the class.

The cascade still merges and interpolates once for every other field: `DotenvLayer.raw_values` keeps the merged text from before the pass, and each opted-out field reads that view through [`resolve_env_value()`][dotenvmodel.loading.resolve_env_value]. Precedence is unaffected — an opted-out field resolves from the process environment first (unless `override=True`), and process-environment values, `load_from_dict()` values, and `default_factory` results are never interpolated in any mode.

`read_env_files(interpolate=False)` is the whole-cascade switch for direct callers of the reader: no pass runs, so `values` holds the same literal text as `raw_values`. Because the reader never records the reference base, nothing can re-interpolate later — a lookup with `interpolate=True` against such a layer returns the literal text too, and `read_environ` has nothing left to influence.

Bare keys (a line with just `KEY`, no `=`) are left unset — python-dotenv's `load_dotenv()` skips them too, so a bare key never satisfies a field with an empty string.

Inline comments on empty values follow `python-dotenv>=1.2.4` rules: an unquoted empty value followed by whitespace and `# comment` (e.g., `KEY= # comment`) parses as `""`, whereas a `#` immediately after `=` with no preceding whitespace (e.g., `KEY=#value`) is kept as literal data `"#value"`.

## Reading a Single .env File

`read_env_file()` parses exactly one explicit file and returns a [`DotenvLayer`][dotenvmodel.loading.DotenvLayer] — no sibling `.env*` probing, no `ENV` selector, and no `DOTENV_*` knobs. It is the reader for operational scripts, preflight checks, and test harnesses that need one file in isolation. Like every dotenvmodel reader, it never mutates `os.environ`.

```python
from dotenvmodel import read_env_file

layer = read_env_file("/app/config/.env.production")
layer.values["DATABASE_URL"]

# Optional file: tolerate absence, fail on everything else
layer = read_env_file("/app/config/.env.local", missing_ok=True)

# Keep every value exactly as written, never resolving ${VAR}
layer = read_env_file("/app/config/.env", interpolate=False)
```

The contract relative to `read_env_files()`:

- **One file, no cascade.** Only the named path is read — sibling `.env`, `.env.local`, and `.env.{env}` files are ignored. `files` is `(path,)` (or `()` for a tolerated missing file) and `base_dir` is that path's parent.
- **Hermetic environment by default.** `read_environ=False` is the default, so ambient environment variables never seed `${VAR}` interpolation — only keys defined earlier in the same file resolve. `read_environ=True` opts in, and still never merges the process environment into `values`. This knob is decoupled from `DOTENV_READ_ENVIRON`, which is not consulted.
- **`missing_ok=True` suppresses absence only.** A missing file, missing parent directory, or broken symlink logs `DEBUG` and returns an empty layer; a directory always raises `IsADirectoryError`, and a non-directory ancestor, unreadable file, or invalid UTF-8 still raises even when `missing_ok=True`.
- **Lexical, absolute metadata.** A relative path is joined onto the current working directory without `resolve()`, symlink following, `..` normalization, or `expanduser()`, so a symlink to a file keeps its link path in `files`.

The same interpolation syntax, duplicate-key warnings, bare-key handling, and `raw_values` semantics apply as for the cascade — see [Variable Interpolation](#variable-interpolation).

## Reading the Cascade Directly

`read_env_files()` is the pure reader behind `load()`: it merges the cascade for one environment and returns a [`DotenvLayer`][dotenvmodel.loading.DotenvLayer] without creating a config or touching `os.environ`. Three additions are useful outside `load()`:

- **`params=`** accepts a resolved [`LoadParams`][dotenvmodel.loading.LoadParams] record — typically `config.loaded_with()` — so the reader uses exactly the environment, directory, `.local`, `read_environ`, and `read_dotfiles` settings a previous load resolved. An explicit keyword still wins over the record, which wins over the ambient `ENV` / `DOTENV_*` variables. `LoadParams.override` is not consulted: precedence between the process environment and the file layer is applied by the consumer, not by the reader.
- **`read_dotfiles=False`** skips all filesystem probing and returns an empty layer, so a dotfile-free deployment never needs a readable `env_dir`. `DOTENV_READ_DOTFILES=false` and `params` can supply the same setting.
- **`export_to_environ(...)`** on the returned layer is the explicit opt-in write into `os.environ` (or any mapping), described below.

```python
from dotenvmodel import read_env_files

# The same settings a previous load resolved
layer = read_env_files(params=config.loaded_with())

# No filesystem probing at all (12-factor: config comes from the process env)
layer = read_env_files(read_dotfiles=False)
```

### Exporting to the Process Environment

Every reader is hermetic: `load()`, `read_env_files()`, and `read_env_file()` never write `os.environ`. Call `export_to_environ()` when another part of the process — an SDK or a child process that reads the environment directly — must see the merged values:

```python
layer = read_env_files(env="dev")

written = layer.export_to_environ()  # existing keys win (default)
written = layer.export_to_environ(override=True)  # dotfile values win
written = layer.export_to_environ(keys=["DATABASE_URL"])  # allowlist
written = layer.export_to_environ(interpolate=False)  # raw .env text
```

- **Existing keys win by default.** `override=False` skips any name already present in the target mapping, including one set to `""`, matching the load cascade's presence-based precedence.
- **`keys` is an allowlist.** Names absent from the layer are skipped silently, so a fixed request stays safe against an empty layer. Pass a list, not a bare string.
- **`interpolate` picks the view.** `True` (the default) writes `values`; `False` writes `raw_values`, the text before `${VAR}` resolution.
- **Nothing sensitive is reported.** The return value is the tuple of names actually written, in write order — never the values — and only those names are logged, at `DEBUG`.

Exported keys become process-environment variables, which subsequent `Config.load()` calls prefer over `.env` files unless `override=True` (or `read_environ=False`). Argument validation finishes before the first write, so a `TypeError` for invalid `override`, `interpolate`, or `keys` leaves the target mapping untouched.

## The `env` Parameter

The `env` parameter selects which environment-specific files to load. If not provided, the class's `env_selector_var` (when set) takes precedence, followed by the `ENV` environment variable and then the `"dev"` default.

```python
# Auto-detect from ENV environment variable, default "dev"
config = AppConfig.load()

# Explicit environment
config = AppConfig.load(env="prod")

# Test environment
config = AppConfig.load(env="test")
```

!!! tip "Selecting the environment from your `.env` files"

    `env=` can itself be computed from the base files — read `ENV` from `.env` then `.env.local` with python-dotenv's `dotenv_values()` and pass the result to `load()`:

    ```python
    from dotenv import dotenv_values


    def env_from_base_files() -> str | None:
        for name in (".env", ".env.local"):
            value = dotenv_values(name).get("ENV")
            if value:
                return value
        return None


    config = AppConfig.load(env=env_from_base_files())
    ```

    `None` falls through to the selector/`ENV` tiers, so a missing key behaves exactly like not passing `env=` at all. Precedence is the caller's choice in code: as written, the file wins; `os.getenv("ENV") or env_from_base_files()` flips it to process-wins. The selector runs before the load — in the knob channel, not the value channel — so it composes with `read_environ=False`, which excludes `os.environ` as a *value* source only. For per-directory environment exports without any code, [direnv](https://direnv.net/) is the ecosystem-standard tool.

!!! warning "Valid environment names"

    Environment names must only contain alphanumeric characters, hyphens, and underscores. This prevents path traversal attacks. Invalid names raise `ValueError`.

## The `env_selector_var` Class Setting

A process often hosts several prefixed config classes that each need a different cascade environment. `env_selector_var` names the process environment variable that selects the environment for one class, so those classes do not have to share the process-wide `ENV`:

```python
class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    env_selector_var = "APP_ENV"  # absolute name — env_prefix is not applied
    debug: bool = Field(default=False)


# APP_ENV=prod in the environment
config = AppConfig.load()
config.loaded_with().env  # "prod"
```

When `load()` receives no explicit `env`, the name resolves through these tiers:

| Tier | Source |
|------|--------|
| 1 | non-empty `os.environ[env_selector_var]` |
| 2 | non-empty `ENV` |
| 3 | `"dev"` |

- An explicit `load(env=...)` argument always wins — the selector is only consulted when `env` is `None`.
- An empty selector value falls through to `ENV`, exactly like an empty `ENV` is treated as unset.
- A non-empty but invalid selector value raises `ValueError` (the same path-traversal guard applies).
- The selector name is **absolute**: `env_prefix` is not prepended, just like a field `alias`.
- The selector is load-control configuration, not a field value: it is read from `os.environ` even when `read_environ=False` (the same channel as `ENV` and the `DOTENV_*` knobs).
- The resolved environment is recorded in `LoadParams`, so a bare `reload()` keeps the environment it loaded with even if the selector variable changes afterwards.

The setting is validated at class-definition time: it must be `None` (the default) or a non-empty string. It is inherited by subclasses. Only the class you call `load()` on is consulted — a nested config class's own `env_selector_var` is inert during a parent load, and `read_env_files()` has no class context and never consults a selector (it resolves `env` from its argument or `ENV`).

## The `override` Parameter

Controls whether `.env` file values beat existing environment variables. The default is `False`: real environment variables take precedence over `.env` files — the convention used by pydantic-settings, dynaconf, django-environ, and the other settings libraries dotenvmodel surveyed.

```python
# Env vars take precedence over .env files (default)
config = AppConfig.load(override=False)

# Opt in: .env files override env vars
config = AppConfig.load(override=True)
```

| `override` | Behavior |
|------------|----------|
| `False` (default) | Existing environment variables take precedence over `.env` files |
| `True` | `.env` file values override existing environment variables |

!!! tip "When to use `override=True`"

    Use `override=True` when the `.env` files are the intended source of truth and the ambient environment is untrusted — for example, a developer laptop with stray exported variables. Containerized deployments that inject config via environment variables (12-factor) should keep the default.

### `DOTENV_OVERRIDE` Environment Variable

Flip precedence without code changes — useful as a migration escape hatch for code that depended on the old default:

```bash
export DOTENV_OVERRIDE=true
python your_app.py
```

An explicit `override=` argument always wins over `DOTENV_OVERRIDE`.

## The `env_dir` Parameter

By default, dotenvmodel looks for `.env` files in the current working directory. You can specify a custom directory.

```python
from pathlib import Path

# Custom .env file directory
config = AppConfig.load(env_dir=Path("/app/config"))
```

### `DOTENV_DIR` Environment Variable

If `env_dir` is not provided, dotenvmodel checks the `DOTENV_DIR` environment variable:

```bash
# Set via environment variable
export DOTENV_DIR=/app/config
python your_app.py
```

```python
# No env_dir needed — reads from DOTENV_DIR
config = AppConfig.load()
```

!!! note "Precedence"

    The `env_dir` parameter takes precedence over the `DOTENV_DIR` environment variable, which takes precedence over the current working directory.

### Relative `Path` Values and `env_dir`

A `Path` field declares where its relative values anchor. By default they resolve
against the process working directory, which is what `Path.resolve()` does. A
field that opts in with `resolve_relative_to="env_dir"` resolves them against
the load's resolved base directory instead:

```python
class StorageConfig(DotEnvConfig):
    cache_dir: Path = Field(resolve_relative_to="env_dir")
```

```bash
# /app/config/.env
CACHE_DIR=cache/models
```

```python
config = StorageConfig.load(env_dir=Path("/app/config"))
assert config.cache_dir == Path("/app/config/cache/models").resolve()
```

The anchor follows every surface that resolves a field: `load()`, `reload()`
(including a bare reload that reuses the recorded `env_dir`), `load_field()` /
`load_field_with_source()`, a layered `load(overrides=...)`, and
`with_overrides()` on a loaded instance. Each nested section keeps the anchor of
the load it belongs to.

Three cases deliberately do not follow the anchor:

- Absolute values and `~/` values already name their own location.
- `load_from_dict()` has no `env_dir` context, so relative paths fall back to the
  working directory. An instance created that way keeps that fallback for
  `with_overrides()` too.
- A supplied `DotenvLayer` is read as a value snapshot, so its own `base_dir` is
  never used as the anchor. `load_field()` anchors to the `env_dir` it resolved
  from its arguments or the recorded `LoadParams`.

A Windows value that is drive-relative (`C:folder`) or root-relative (`\folder`)
is rejected with a `TypeCoercionError`, because where it points depends on a
current drive that the base directory cannot supply.

## The `read_dotfiles` Parameter

Set `read_dotfiles=False` to skip the `.env` cascade entirely: no files are probed, no `No .env files found` message is logged, and an unusable `env_dir` does not raise — neither `FileNotFoundError` for a missing directory nor `NotADirectoryError` for a path that isn't one. Fields resolve from the process environment and field defaults only — and `override` has nothing to promote in this mode.

```python
# Resolve from real env vars and defaults only — no .env files touched
config = AppConfig.load(read_dotfiles=False)
```

This is the right mode for processes whose configuration is fully injected via environment variables (12-factor platforms, CI runners) and for avoiding surprises from a stray `.env` file in the working directory.

The `DOTENV_READ_DOTFILES=false` environment variable has the same effect; an explicit argument wins over the env var.

## The `read_environ` Parameter

Set `read_environ=False` to exclude the process environment as a *value* source: fields resolve from the `.env` cascade and field defaults only — in both override modes, since with no process-env layer `override` becomes moot (there is nothing for it to promote or demote). The exclusion covers `${VAR}` interpolation too: both the file-value base and the string-default base resolve against the merged dotfile values alone, so a variable defined only in `os.environ` resolves to `""` (or its `:-` default), and a string default with no dotfile behind it resolves against an empty base.

```python
# The .env cascade is the only external source — ambient env vars are ignored
config = AppConfig.load(read_environ=False)
```

This is the mirror of `read_dotfiles=False` for the same problem from the other side: a developer laptop or CI runner with stray exported variables that silently beat the `.env` files. Use it when the `.env` files are the intended source of truth and the ambient environment is untrusted.

!!! note "The knob channel is unaffected"

    `read_environ=False` excludes `os.environ` as a *value* source only. The knobs themselves — `ENV`, `env_selector_var`, `DOTENV_DIR`, `DOTENV_OVERRIDE`, `DOTENV_READ_DOTFILES`, `DOTENV_READ_ENVIRON`, `DOTENV_LOAD_LOCAL` — still resolve from the process environment, so the env-var tier keeps steering a `read_environ=False` load.

Both knobs can be combined: `load(read_dotfiles=False, read_environ=False)` is allowed and is the hermetic defaults-only mode — fields resolve from `Field(default=...)` values, required fields still raise `MissingFieldError`, and a string default's `${VAR}` references resolve against an empty base. `load_from_dict()` deliberately does not offer this mode; its template defaults resolve against the process environment (see [Loading from a Dictionary](#loading-from-a-dictionary)).

The `DOTENV_READ_ENVIRON=false` environment variable has the same effect; an explicit argument wins over the env var.

## The `load_local` Parameter

Controls whether the gitignored `.local` files (`.env.local` and `.env.{env}.local`) are read:

- `load_local=False` excludes them in **every** environment.
- The default includes them — **except** when the resolved environment is `test` (matched case-insensitively), where they are skipped automatically. `.env.test` itself is still read. This extends the Next.js / dotenv-flow rule, which skips only `.env.local` in test and still loads `.env.{env}.local` — dotenvmodel skips both, because a gitignored `.env.test.local` must not decide test outcomes either: tests should produce the same results for everyone.

```python
# Tests: .env.local and .env.test.local are skipped by default
config = AppConfig.load(env="test")

# Opt back in (DOTENV_LOAD_LOCAL=true works too)
config = AppConfig.load(env="test", load_local=True)
```

!!! note "Non-test environments are unaffected"

    In `dev`, `prod`, `staging`, or any custom environment, `.local` files are read by default, exactly as before.

## Behavior Knobs: Argument > Environment Variable > Default

A fresh `load()` — and the first, cache-cold `cached()` call — resolves every behavior knob through the same three tiers: an explicit (non-`None`) argument wins, then a well-known environment variable, then the documented default:

| Behavior | Parameter | Env var | Default |
|---|---|---|---|
| Environment name | `env` | `ENV` | `"dev"` |
| Base directory | `env_dir` | `DOTENV_DIR` | current working directory |
| Read dotfiles at all | `read_dotfiles` | `DOTENV_READ_DOTFILES` | `True` |
| Read the process environment | `read_environ` | `DOTENV_READ_ENVIRON` | `True` |
| Dotfiles beat process env | `override` | `DOTENV_OVERRIDE` | `False` |
| Include `.local` files | `load_local` | `DOTENV_LOAD_LOCAL` | `True`, except `False` when env is `test` |

Boolean env vars parse case-insensitively (`true/1/yes/on` vs `false/0/no/off`). Any other value logs a warning naming the variable and falls back to the default — a stray env var never crashes a load.

Explicit boolean arguments (`override`, `read_dotfiles`, `read_environ`, `load_local`) are tri-state: each must be a real `bool`, or `None` to defer to the next tier. Passing `"false"`, `0`/`1`, or a container raises `TypeError` naming the option and offending type before any file I/O. Strict `bool` options elsewhere, such as `validate` on `load_from_dict()` and the primitive readers' own flags, accept only a real `bool`. `read_env_files()` validates `load_local`, `read_environ`, and `read_dotfiles` as `bool` or `None`, and requires `interpolate` to be a `bool`; `read_env_file()` requires `read_environ`, `interpolate`, and `missing_ok` to be `bool`s.

The environment name has one class-level tier above `ENV`: when `env` is `None` and the class sets [`env_selector_var`](#the-env_selector_var-class-setting), that variable's non-empty value is used. It is not a per-call argument, so it does not appear in the table above.

The resolved values are recorded on the instance as a `LoadParams` (returned by `loaded_with()`), and they are exactly what a bare `reload()` repeats. The record is installed before `post_load()` runs, so the hook sees the parameters of the load that is running; on `reload()` it sees the new record, and the previous one stays on your instance if the reload fails.

Beyond the hermetic single-field combination described under [Loading a Single Field](#loading-a-single-field), two paths deliberately deviate from the full tier walk: `reload()` on an instance that has recorded parameters substitutes the recorded values for the env-var tier (see [Reusing Original Parameters](#reusing-original-parameters)), and a warm `cached()` ignores its arguments entirely; it only warns when they resolve differently from the recorded `LoadParams`. A load knob that is neither a `bool` nor `None` is still rejected with `TypeError` on every `cached()` path, including a warm cache and a `cached_override()` block, before cache state is touched.

## Loading from a Dictionary

Use `load_from_dict()` for testing or when you have config values from a non-environment source. This bypasses `.env` file loading entirely. Any `Mapping[str, str]` is accepted — including a read-only view such as `types.MappingProxyType` — and is neither copied nor mutated.

Every key and value is validated up front before any field is resolved, and used entries are read again during resolution, so supply a side-effect-free, inexpensive mapping. A non-`Mapping` argument, or a mapping with a non-`str` key or value, raises `TypeError` naming only the offending type and never echoing keys or values, because the mapping may carry real secrets. The `validate` option must be a real `bool`; any other value raises `TypeError` before the config is instantiated or fields are resolved.

```python
# Load from dictionary for testing
config = AppConfig.load_from_dict(
    {
        "DATABASE_URL": "postgresql://localhost/test",
        "API_KEY": "test-key",
        "DEBUG": "true",
        "PORT": "8000",
    }
)

# Skip validation if needed
config = AppConfig.load_from_dict(data, validate=False)
```

!!! tip "Keys can be field names or env var names"

    Dictionary keys can be either the env var name (e.g., `"DATABASE_URL"`) or the field name (e.g., `"database_url"`). Env var names take precedence.

!!! warning "Nested `load_from_dict()` keys must use the emitted env var names"

    This section is about `load_from_dict()` keys, which may be env var names — not the [`overrides=` mapping of `load()`](#layered-overrides), which is keyed by Python field names. For a config with nested sections, key nested `load_from_dict()` values by their emitted leaf env var names (e.g., `"APP_OIDC_PORT"`). Dotted identities such as `"oidc.port"` (as published in `describe()` output) are not accepted input keys — they are silently ignored, as is a nested section's own env var (e.g., `"APP_OIDC"` as emitted by `recursive=False` describe output, a non-loadable placeholder). A bare field name (`"port"`) resolves independently in the parent and every nested section, so it can set the same field name in more than one section.

!!! note "No hermetic-template mode here"

    `load_from_dict()` has no `read_dotfiles` / `read_environ` knobs: its values come from the mapping, and a string default's `${VAR}` template resolves against the process environment — documented behavior, unchanged. Callers wanting a hermetic template load (no dotfiles, no process environment in the interpolation base) should use `load(read_dotfiles=False, read_environ=False)` instead.

!!! warning "Use `load()` in production"

    `load_from_dict()` is designed for testing. In production, always use `load()` to read from environment variables and `.env` files.

## Loading a Single Field

`load_field()` resolves one leaf field through the same cascade and field pipeline `load()` uses, without loading the rest of the config tree. Use it for a bootstrap script, a CLI subcommand, a health check, or a pre-startup hook that needs a single typed, validated value before the rest of the configuration can load:

```python
class Database(DotEnvConfig):
    env_prefix = "APP_DB_"
    host: str = Field(default="localhost")
    port: int = Field(default=5432, ge=1, le=65535)


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    database_url: str = Field()  # required: load() needs it, load_field() does not
    log_level: str = Field(default="INFO")
    db: Database = Field(default_factory=Database)


# Works even though APP_DATABASE_URL is unset:
log_level = AppConfig.load_field("log_level")
db_port = AppConfig.load_field("db.port")
```

The argument is a **Python field path**, never an environment variable name: a top-level leaf is its own name (`"log_level"`), and a nested leaf is its exact dotted path from the class (`"db.port"`, `"cluster.primary.host"`). Only leaves resolve — a nested section container (`"db"`) is not a value, so ask for one of its fields. The path is checked against the schema before any dotfile is read, so a typo raises `ValueError` even when `env_dir` does not exist; its message names the offending path and, where it can, the mistake (a section container, or an environment variable name) plus the leaf paths that are available. `iter_fields()` enumerates them.

Every knob this method shares with `load()` works exactly as it does there — `env`, `override`, `env_dir`, `read_dotfiles`, `read_environ`, `load_local`, and the class's `env_selector_var` — and the value goes through the same inherited `SectionPolicies`, coercion, constraints, `Field(validator=...)` / `@field_validator` hooks, and sensitive-value redaction, so `AppConfig.load_field("db.port")` equals what `AppConfig.load().db.port` receives for the same arguments when the enclosing section is active, before any `post_load()` hook rewrites it. One combination drops the ambient tier entirely: `read_dotfiles=False` with an `environ=` mapping and no `params=` record consults no load-control knob from the process environment at all (see below).

`environ=` resolves one field against a mapping you supply instead of `os.environ`, with no process-environment values read as field or interpolation sources. Use it in tests, in a CLI that has already parsed its own environment, or wherever one process resolves several tenants. The mapping is the `${VAR}` base for dotfile values and for literal string defaults too, so it cannot pull an ambient secret in through a `${SECRET}` reference. It may be any `Mapping`, including a read-only `types.MappingProxyType`:

```python
port, source = AppConfig.load_field_with_source(
    "db.port", read_dotfiles=False, environ={"APP_DB_PORT": "6543"}
)
assert (port, source) == (6543, "environ")
```

The mapping is a source in its own right, so it wins over a recorded or ambient `read_environ=False` (`params=LoadParams(read_environ=False, ...)` or `DOTENV_READ_ENVIRON=false`). An empty mapping is still explicit: no field value or `${VAR}` reference falls back to `os.environ`. Pairing it with an explicit `read_environ=False` raises `ValueError`, because nothing would be read from it. Field lookup and interpolation stay exact-case on every platform. The load-control knobs themselves (`ENV`, the class's `env_selector_var`, `DOTENV_DIR`, `DOTENV_OVERRIDE`, `DOTENV_READ_DOTFILES`, `DOTENV_LOAD_LOCAL`) still resolve through `resolve_load_params()` from the process environment — except when the mapping is paired with an explicit `read_dotfiles=False` and no `params` record: that lookup is fully hermetic already, consulting no control knob, with unset arguments taking their documented defaults (`env="dev"`, `env_dir` the current working directory, `override=False`, `load_local` off in the `test` environment). Outside that shape, pass explicit knobs or a resolved `params` record when a lookup must be fully hermetic. A supplied `dotenv_layer=` is never re-interpolated, so with a snapshot `environ=` supplies only the field lookup and string-default templates.

`params=` and `dotenv_layer=` let several lookups share one resolved snapshot. Assemble the pair from one resolved `LoadParams` record — either `config.loaded_with()` or `resolve_load_params(..., env_selector_var=AppConfig.env_selector_var)` — and pass that same `params` into `read_env_files(params=params)`. Passing `env_selector_var=AppConfig.env_selector_var` when `env` is omitted keeps class-scoped selectors aligned with `load()`. `params` supplies every knob left unset, and `dotenv_layer` is consumed verbatim so the cascade is read once and later calls neither probe the filesystem nor re-interpolate its values. Because a `DotenvLayer` holds the already-merged, already-interpolated snapshot rather than the knobs used to read it, later explicit lookup knobs (such as `read_environ=False` or `load_local=False`) affect only per-field process-environment lookup and string-default interpolation — they do not re-read the cascade, drop `.local` keys already merged into the layer, or rewrite/undo `${VAR}` interpolation already applied when the layer was read. An explicit keyword still wins over the record, which wins over the ambient `ENV` / `DOTENV_*` tier. A supplied layer wins over a recorded or ambient `read_dotfiles=False`, because the snapshot is already in hand; an explicit `read_dotfiles=False` together with a layer raises `ValueError`, because nothing would be read from it. `params=config.loaded_with()` carries the load settings only — it never replays the overrides a `load(overrides=...)` adopted.

```python
from dotenvmodel import read_env_files, resolve_load_params

# Pair one resolved record (including the class's env_selector_var when `env` is omitted)
# with the layer read from that same record.
params = resolve_load_params(env="prod", env_selector_var=AppConfig.env_selector_var)
layer = read_env_files(params=params)  # one cascade read

log_level = AppConfig.load_field("log_level", params=params, dotenv_layer=layer)
db_port = AppConfig.load_field("db.port", params=params, dotenv_layer=layer)
```

Only that field is touched. Nothing else is resolved or validated, so:

- A missing unrelated required field does not matter.
- `extra_policy` (`"warn"` or `"forbid"`) never runs: it governs a whole load's namespace.
- No `post_load()` hook runs, on the root class or on a nested section — cross-field invariants are outside what a single field can prove.
- Optional-section activation (`Optional[NestedConfig]`) is **not** evaluated: resolving a leaf inside an optional nested section resolves that leaf as if its enclosing section were active (returning its default or raising `MissingFieldError`), even when full `load()` would leave the section `None`.

`validate=False` skips the built-in constraints (`ge`/`le`, `choices`, `min_length`, …) exactly as it does in `load()`, while coercion and the custom hooks still run; they may transform the value, and transformation is part of loading. `validate` must be a real `bool`, while each load knob (`override`, `read_dotfiles`, `read_environ`, `load_local`) must be a real `bool` or `None` to defer to the next tier; any other value raises `TypeError` before the schema walk or any file I/O. A hook declared on a nested section binds to an instance of that section class, not to the root class. That instance is bare, because no sibling field was loaded, so its sibling attributes are `None`: a hook must judge the value it is handed rather than other fields.

### Single-Field Provenance and Explicit Values

`load_field_with_source()` is the same lookup, returning the resolved value together with the [`FieldSource`](../api-reference/config.md) that supplied it. A single-field lookup reports `"environ"` for the process environment or an explicit `environ=` mapping, `"dotenv"` for the dotfile cascade, and `"default"` when the field's own default was used — matching what `load()` records in `field_sources` for an active leaf without overrides:

```python
level, source = AppConfig.load_field_with_source("log_level")
if source == "default":
    print("APP_LOG_LEVEL was not configured; using", level)
```

Both methods accept `require_explicit=True`, which turns that provenance into an enforcement rule: it guarantees the returned value came from an external source (`"environ"` or `"dotenv"`) rather than the field's own default, raising `MissingFieldError` otherwise. The check runs before `default_factory`, a `${VAR}` default template, and default validation, so an unconfigured secret-backed field fails without being resolved at all. Any value from an external source still passes, including a blank `""` that is itself the configured value for an `Optional[T]` field (`None`), a `str`, a collection, or a declared blank `Literal`/`Enum` member; a blank that would fall back for a non-`Optional` field raises instead. The rule stays active with `validate=False`:

```python
# Succeeds only when APP_DB_PORT came from the environment or a .env file.
port, source = AppConfig.load_field_with_source("db.port", require_explicit=True)
assert source in {"environ", "dotenv"}
```

For an active leaf without overrides, `require_explicit=True` matches [`fields_set`](../api-reference/config.md) on a full `load()`. Two deliberate exceptions apply by design:

- **Leaf-only optional sections:** single-field lookups never evaluate optional-section activation (`Optional[NestedConfig]`), so a leaf inside an inactive or required optional section can succeed with external provenance (for example, `""` on a `str` leaf, which never activates a section) even when a full `load()` leaves that section `None` or raises `MissingFieldError` for it.
- **Non-replayed overrides:** recorded `load(overrides=...)` entries count in the loaded instance's `fields_set`, whereas `params=config.loaded_with()` carries load settings only and never replays overrides, so an override-only field still raises `MissingFieldError` under `require_explicit=True`.

A mistyped `require_explicit` — anything that is not a `bool` — raises a `TypeError` naming only the argument's type, before the schema walk or any I/O, like the boundary checks on `params`, `dotenv_layer`, and `environ`.

## Checking for Unknown Variables Before Load

A multi-config application can check the whole set once, before any config is loaded. `find_unknown_env_vars()` scans the same two sources `load()` uses — the merged `.env` cascade and the process environment — across every class you give it, so a variable belonging to one class is never reported by another class's `extra_policy`:

```python
from dotenvmodel import find_unknown_env_vars

for unknown in find_unknown_env_vars([AppConfig, WorkerConfig], env="prod"):
    print(unknown.name, unknown.sources, unknown.suggestions)
# APP_PROT ('dotenv',) ('APP_PORT',)
```

Recognition is exactly [`extra_policy`](prefixes.md#strict-unknown-key-handling)'s: every leaf field's env-var name (aliases included), nested sections, the root classes' `env_selector_var` names, and every class's `extra_ignored_vars` / `extra_ignored_prefixes`. Reports are sorted by name and carry the source(s) each key was found in; `suggestions` are close matches among the scanned schemas' declared names, compared with the variable's own declared `env_prefix` stripped so a shared prefix stem cannot inflate the match. Only names are reported — scanned values are never returned or expanded.

`find_unknown_env_vars()` is the unknown-only projection of `inspect_env_vars()`, which returns the same scan as a names-only `EnvScanReport` and also lists the names the classes recognize and the names they exempt. Each name carries its own `sources` attribution on the report, so you can tell whether a recognized or exempted variable came from a dotfile, the process environment, or both, not just the unknown ones:

```python
from dotenvmodel import inspect_env_vars

report = inspect_env_vars([AppConfig, WorkerConfig], env="prod")
print(report.recognized, report.ignored)
print(report.sources["APP_PORT"])
# ('dotenv', 'environ')
```

Exact-ignored names are excluded from suggestions by default. Pass `include_ignored_in_suggestions=True` to either function to let a near miss suggest an `extra_ignored_vars` entry declared by the classes or the call, whether or not it is currently set. Declared names still rank ahead of ignored ones that share their comparison key — two names whose folded suffix is the same, such as `APP_PORT` and `APP_Port`; between two different keys the similarity score decides, and `difflib` orders an exact score tie. Prefix exemptions are never suggested, and combining the flag with `include_suggestions=False` raises before any dotfile is read.

Both functions take the same knobs as `load()` (`env`, `env_dir`, `override`, `read_dotfiles`, `read_environ`, `load_local`), plus an explicit `environ` mapping or an already-read `dotenv_layer` to scan instead. Pass a resolved `LoadParams` record as `params=`, typically `config.loaded_with()` or `resolve_load_params(..., env_selector_var=Config.env_selector_var)`, to reuse the settings that call settled: an explicit non-`None` keyword still wins, and a supplied record never consults ambient `ENV`, a class's `env_selector_var`, or the `DOTENV_*` variables, so classes with differing selectors do not conflict. When `env=` is omitted, a bare `resolve_load_params()` ignores class-level `env_selector_var` selectors and falls back to `ENV`, so prefer `config.loaded_with()` or pass `env_selector_var=` explicitly whenever a class declares a custom selector.

```python
from dotenvmodel import inspect_env_vars, resolve_load_params

params = resolve_load_params(env="prod", read_environ=False)
report = inspect_env_vars([AppConfig, WorkerConfig], params=params)
```

They ignore the classes' `extra_policy_scope`; the sources they scan are exactly the ones these arguments select, so pass `read_environ=False` to leave the ambient environment out of a pre-flight check. Invalid arguments raise before any dotfile is read: a non-`bool` `include_suggestions` or `include_ignored_in_suggestions`, a load knob (`override`, `read_dotfiles`, `read_environ`, `load_local`) that is neither a `bool` nor `None`, `include_ignored_in_suggestions=True` with `include_suggestions=False`, a bare `str` ignore iterable, a `params` that is not a `LoadParams` record or a hand-built record whose boolean fields are neither `bool` nor `None`, a hand-built `LoadParams` record that still has unresolved (`None`) fields after explicit keyword overrides and `dotenv_layer`/`environ` promotions, a cyclic config tree, conflicting `env_selector_var` settings without `env=` or a supplied record when the scan reads the dotfile cascade, or `read_dotfiles=False` together with `dotenv_layer`. See [Diagnostics API Reference](../api-reference/diagnostics.md) for the full contract, including the prefix-scope requirement when the scan reads the unbounded process environment.

## Reloading Configuration

The `reload()` method lets you refresh configuration at runtime without creating a new instance. This is useful for picking up environment changes or switching environments.

```python
import os

# Load initial configuration
config = AppConfig.load(env="dev")
print(config.port)  # 8000

# Later, when environment variables change...
os.environ["PORT"] = "9000"

# Reload the configuration
config.reload()
print(config.port)  # 9000
```

### Reusing Original Parameters

By default, `reload()` reuses the same six resolved parameters (`env`, `override`, `env_dir`, `read_dotfiles`, `read_environ`, `load_local`) recorded by the original `load()` call. Recorded values win over the `DOTENV_*` env-var tier, so a bare `reload()` never silently changes behavior — only the field *values* are re-read from the live environment and files:

```python
config = AppConfig.load(env="dev", override=True)
config.reload()  # Uses env="dev", override=True (and every other recorded parameter)
```

An instance loaded via `load_from_dict()` has nothing recorded; its `reload()` resolves all six parameters from the tiers.

A nested section records the same parameters as its root, so `config.section.loaded_with()` reports them and a direct `config.section.reload()` replays them even after the working directory or `DOTENV_DIR` changes. That direct reload records the parameters it resolves for that section; the root keeps its own. `load_from_dict()` records nothing on either the root or its sections.

### Overriding Parameters During Reload

You can override any parameter by passing new values:

```python
# Switch to production environment
config.reload(env="prod")

# Change override behavior
config.reload(override=False)

# Stop reading .env files from here on
config.reload(read_dotfiles=False)
```

### Overrides Across Reloads

Layered overrides are recorded on the instance they were applied to, so a bare `reload()` replays them the same way it replays the six load parameters — a hot-reloaded config keeps its programmatic layer instead of silently dropping back to the environment cascade:

```python
config = AppConfig.load(overrides={"db": {"port": 5433}})

# ... APP_DB_HOST changes in the environment ...
config.reload()
assert config.db.port == 5433  # the override is still applied
assert config.db.host != "localhost"  # its siblings are refreshed
```

A `reload()` that passes `overrides` replaces the whole tree once it succeeds; `reload(overrides={})` clears it explicitly and reloads from the cascade and defaults alone.

```python
# Replace the recorded overrides
config.reload(overrides={"debug": True})

# Drop them and go back to the cascade
config.reload(overrides={})
```

Override values are held privately and render as field paths only (`_RecordedOverrides(db.port)`), never as values. Because the snapshot retains caller-supplied values in their original Python form, including plain strings for sensitive fields, a config that has recorded overrides refuses to be pickled: `pickle.dumps(config)` raises `TypeError` until `reload(overrides={})` clears them. Without recorded overrides, this guard does not apply; existing type-specific restrictions such as `SecretStr`'s pickle guard are unchanged. See [SECURITY.md](https://github.com/AZX-PBC-OSS/dotenvmodel/blob/main/SECURITY.md).

!!! info "A failed reload is atomic for instance state"

    A reload stages every field — nested sections, `extra_policy` checks, `@field_validator` hooks, and `post_load()` included — on an isolated clone of the instance. Your instance's field values, custom attributes, `__slots__` bindings, recorded load parameters, recorded overrides, and provenance (`is_loaded`, `field_sources`, `field_env_vars`, `fields_set`) are replaced only after all of that succeeds, so a `reload()` that raises leaves the instance exactly as it was.

    Both instance-bound `@field_validator` methods and `post_load()` execute against that temporary staging clone during `reload()`, not your live instance, and the clone's attributes are cleared once `reload()` completes. Hooks must not retain or publish `self` or bound methods of `self` in external registries, caches, or callbacks — register the instance after `load()` or `reload()` returns instead.

    The staging clone is shallow, so it cannot roll back in-place mutation of an object that is already shared: a mutable custom attribute, a mutable slot value, a `default_factory` that returns a shared object (apart from a `Path`-containing collection rebuilt during default finalization), or anything mutated outside the config (I/O, registries, caches). Keep such objects immutable, or treat their contents as outside the reload's atomicity guarantee.

!!! info "reload() returns the same instance"

    `reload()` returns `self`, making it useful for method chaining:

    ```python
    config.reload(env="prod").port
    ```

!!! warning "Thread safety"

    `DotEnvConfig` instances are **not thread-safe** during `reload()`. In multi-threaded environments, use a lock or create a new instance via `load()` instead of calling `reload()` on a shared instance.

## Caching a Singleton Instance

Application code often needs a single shared config instance that is loaded once and reused everywhere. `cached()` provides this as a built-in: it loads on first call and returns the same instance on every subsequent call, with no re-reading of the environment — unless the class opts into a lifetime with [`cached_ttl`](#expiring-the-cache).

```python
class AppConfig(DotEnvConfig):
    database_url: str = Field()
    port: int = Field(default=8000)


# First call loads from the environment.
config = AppConfig.cached()

# Subsequent calls return the same instance — no re-read.
same_config = AppConfig.cached()
assert config is same_config
```

### Lazy and Thread-Safe

`cached()` is lazy — the environment is read only when a cold cache is populated or a [`cached_ttl`](#expiring-the-cache) entry is refreshed. It is also thread-safe: if multiple threads call `cached()` simultaneously before such a load completes, they race on a lock and only one thread calls `load()`; the rest block and receive the same instance. While the cached entry is live, all calls return immediately without acquiring the lock.

Arguments (`env`, `override`, `env_dir`, `read_dotfiles`, `read_environ`, `load_local`) are used whenever a cold cache is populated, including a refresh after a [`cached_ttl`](#expiring-the-cache) deadline. While a live instance is cached, subsequent calls ignore any arguments and return the existing instance. A warning is logged when the caller's arguments *resolve* differently from the `LoadParams` the cached instance holds — so an accessor that consistently asks for what it already got (however it spells it) stays silent, while a caller asking for something the cache does not hold is told what it actually holds.

Calling `.reload()` on the cached instance mutates it in place; since `cached()` returns that same object, subsequent `cached()` calls see the reloaded values (until any [`cached_ttl`](#expiring-the-cache) deadline passes). A reload also updates what the instance reports as its load arguments, so `reload(env="prod")` is reflected by both `loaded_with()` and the comparison above.

!!! tip "Refreshing a `cached()` singleton on `SIGHUP`"

    A signal-style refresh of a cached singleton is one line — `reload()` refreshes the cached instance in place, so every holder of the `cached()` instance sees the new values:

    ```python
    AppConfig.cached().reload()
    ```

    Use `reset_cached()` followed by `cached()` when a fresh instance is wanted instead of an in-place refresh. A plain `load()` never reads or writes the cache — every `load()` call is a full fresh read — so code that mixes `load()` with `cached()` holds separate instances.

!!! warning "Reentrant `cached()` calls raise `RuntimeError`"

    Calling `cached()` reentrantly for the same class from within that class's own `load()` / `post_load()` / field `validator` hooks raises `RuntimeError`. The internal lock is reentrant, so the nested call would not deadlock — it would see a cold or expired cache and recurse into `load()` without bound, which is why it is rejected. If a hook needs the config instance mid-load, use `self`, or call `cls.load()` directly with re-entry guarding (an unconditional `cls.load()` inside `post_load()` re-runs the hooks and recurses until `RecursionError`).

    Calling `cached()`, `reset_cached()`, or `cached_override()` for **other** classes from those hooks is supported — for example, one class's `post_load()` may call `cached()` on another config class. However, calling `reset_cached()` or entering `cached_override()` for the **same** class whose load or expired refresh is still in flight raises `RuntimeError` (the load installs its instance when it completes, which would silently undo the reset or discard the override). A circular cross-class hook chain (A's hook loads B, B's hook loads A) collapses back onto the first class and likewise raises `RuntimeError`.

    Hooks must not block on another thread (e.g. `thread.join()`) that touches the cache: the internal lock is held for the duration of a load, so the joining thread would hold the lock while the joined thread waits for it — a deadlock the reentrant lock cannot prevent.

### Expiring the Cache

A long-running service may need the singleton to pick up rotated credentials or a flipped feature flag without a signal handler or a deploy. Set the class-level `cached_ttl` and the instance expires on its own:

```python
from datetime import timedelta


class AppConfig(DotEnvConfig):
    cached_ttl = timedelta(minutes=5)  # or a positive number of seconds
    database_url: str = Field()
```

The deadline is measured with a monotonic clock from the moment `load()` finishes, so a slow first load does not eat into the instance's usable lifetime and a system-clock adjustment can neither expire it early nor rejuvenate it. Once the deadline passes, the next `cached()` call drops the expired instance and loads again; concurrent callers still share exactly one refresh. If that refresh raises, the error propagates and the expired instance is not kept — the next call retries the load instead of serving dead values.

`cached_ttl` accepts `None` (the default: never expires), a `timedelta`, or a positive, finite number of seconds; anything else fails at class definition (or on the next `cached()` population if reassigned later). Subclasses inherit it and may override it (including back to `None`), and each exact class keeps its own cache slot, so two subclasses with different TTLs expire independently. Because `cached_ttl` is a reserved class setting, declaring it as a field (annotation-only or with `Field()`/`Required`/`...`) raises `TypeError`; if you need to read a `CACHED_TTL` environment variable into a field, use another attribute name with `Field(alias="CACHED_TTL")`.

`is_cached()` and `peek_cached()` report an expired entry as cold (`False` / `None`) without discarding it or triggering a load. `reload()` is independent of the TTL: it refreshes the values in place and does not restart the clock. A `cached_override()` block never expires while it is active, and exiting it restores the previous cache record exactly — an instance that was already expired stays expired rather than being granted a fresh lifetime.

### Scoped Overrides for Tests

`cached_override()` is a context manager that temporarily replaces the cached instance for the duration of a `with` block and automatically restores the previous state on exit — even if the block raises an exception. This is the **primary recommended tool** for test isolation when a single test needs a different config: it is structurally the same shape as Django's `override_settings` — scoped, self-restoring, and failure-safe.

```python
def test_with_custom_config():
    test_config = AppConfig.load_from_dict({"DATABASE_URL": "postgresql://localhost/test"})
    with AppConfig.cached_override(test_config):
        assert AppConfig.cached() is test_config
    # Previous cached() state (or absence of one) is restored here.
```

Because restoration is automatic and unconditional, `cached_override()` cannot forget to clean up — unlike a bare `reset_cached()` call that a test author might omit, silently leaking state into the next test. Reach for `cached_override()` first when a single test needs a different config; use `reset_cached()` (below) for the coarser case of a blanket fixture teardown between test modules.

!!! warning "Not for concurrent use"

    `cached_override()` is not designed for use while other threads may concurrently call `cached()` on the same class. The override window is not synchronized against concurrent readers beyond the lock-protected set/restore operations, so overlapping a `cached_override()` block with genuinely concurrent cross-thread `cached()` calls is racy in terms of which threads observe the override vs. the restored value. No data corruption occurs, but the observed value is unspecified during the transition.

### Resetting the Cache for Tests

`reset_cached()` is the coarser fallback: it unconditionally clears this class's cached instance so the next `cached()` call will call `load()` again. It is useful as a blanket fixture teardown — for example, clearing everything between test modules — but `cached_override()` (above) should be reached for first when a single test needs a different config, because `reset_cached()` cannot auto-restore and a forgotten call leaks state.

```python
import pytest


@pytest.fixture(autouse=True)
def reset_config_cache():
    yield
    AppConfig.reset_cached()


def test_dev_config(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/dev")
    config = AppConfig.cached()
    assert "dev" in config.database_url


def test_prod_config(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/prod")
    config = AppConfig.cached()
    assert "prod" in config.database_url
```

`reset_cached()` only affects the exact class it is called on — other `DotEnvConfig` subclasses keep their own cached instances.

!!! note "Per-class isolation"

    The cache is keyed by the exact class object. `SubA.cached()` and `SubB.cached()` cache independently, and a subclass of a subclass does not inherit its parent's cached instance.

### Inspecting the Cache Without Loading

`is_cached()` and `peek_cached()` read the cache without calling `load()`. They perform no environment or file I/O, inspect only the exact class's own entry, and see an active `cached_override()` instance:

```python
cached = AppConfig.peek_cached()
if cached is None:
    raise RuntimeError("AppConfig must be loaded before URL validation")
assert_url_is_allowed(cached.base_url)  # runs before any load is triggered

assert AppConfig.is_cached() is True
```

This is the seam for pre-startup checks that must fail closed without triggering a configuration load. A subclass of a cached class reports `False` / `None` until it has been cached itself.

### Not a Substitute for Dependency Injection

`cached()` is a single-config-per-process convenience for the common case where there is no DI framework already in place — scripts, simple services, cases where threading a config parameter through every call is impractical. It is **not** a substitute for dependency injection in applications that already have one.

- **pydantic-settings** deliberately does not ship a singleton/caching accessor itself; the maintainers' position (see [pydantic/pydantic-settings#410](https://github.com/pydantic/pydantic-settings/issues/410)) is that singleton lifecycle is an application concern, not the settings library's.
- **FastAPI**'s own documented settings pattern uses `functools.lru_cache` to avoid re-loading, but the load-bearing mechanism for *testability* is `app.dependency_overrides` — FastAPI's docs steer people toward DI-based overriding for tests, with the cache being an optimization, not the override mechanism.

**Conclusion:** if your application already has an app/request object and a DI mechanism (FastAPI, Flask with a DI extension, `svcs`-style service locators, etc.), prefer injecting the loaded config instance through that mechanism rather than calling `cached()` from deep in the call stack. `cached()` and `cached_override()` exist for the case where there is no DI framework to thread the config through — not to encourage a global-singleton-everywhere style in apps that already have DI.

## See Also

- [Loading API Reference](../api-reference/loading.md) — `read_env_files()`, `read_env_file()`, `LoadParams`, `resolve_load_params()`, `resolve_env_value()`, `get_env_var()`, `get_env_var_name()`, `get_env_var_names()`
- [Diagnostics API Reference](../api-reference/diagnostics.md) — `find_unknown_env_vars()`, `inspect_env_vars()`, and `UnknownEnvVar` for multi-config checks
- [DotEnvConfig API Reference](../api-reference/config.md) — `load()`, `load_field()`, `load_field_with_source()`, `reload()`, `load_from_dict()`, `with_overrides()`, `cached()`, `is_cached()`, `peek_cached()`, `loaded_with()`, `reset_cached()`, `cached_override()`
- [Testing Configuration](testing.md) — Hermetic test seams for configs and the singleton
- [Field Definitions](fields.md) — Defining config fields with `Field()`
- [Validation](validation.md) — Constraint validation
