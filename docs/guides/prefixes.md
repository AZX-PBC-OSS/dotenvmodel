# Environment Prefixes

Use class-level `env_prefix` to namespace environment variables and avoid collisions when multiple config classes read from the same environment.

## Basic Usage

Set `env_prefix` as a class attribute on your `DotEnvConfig` subclass. All field environment variables will be prefixed with this value.

```python
from dotenvmodel import DotEnvConfig, Field


class DatabaseConfig(DotEnvConfig):
    env_prefix = "DB_"  # All fields will be prefixed with DB_
    host: str = Field()
    port: int = Field(default=5432)
    name: str = Field()


# Reads DB_HOST, DB_PORT, DB_NAME from environment
config = DatabaseConfig.load_from_dict(
    {"DB_HOST": "localhost", "DB_PORT": "5433", "DB_NAME": "myapp"}
)
```

## Automatic Uppercasing

Field names are automatically uppercased and prefixed. You don't need to use uppercase in your Python field names:

| Field Name | `env_prefix` | Environment Variable |
|------------|-------------|---------------------|
| `host` | `"DB_"` | `DB_HOST` |
| `port` | `"DB_"` | `DB_PORT` |
| `database_url` | `"APP_"` | `APP_DATABASE_URL` |
| `host` | `""` (none) | `HOST` |

## Aliases Override Prefixes

When you use `alias`, the prefix is **not** applied. Aliases are absolute — they specify the exact environment variable name.

```python
class Config(DotEnvConfig):
    env_prefix = "APP_"

    # Uses alias exactly — reads DATABASE_URL (no prefix)
    db_url: str = Field(alias="DATABASE_URL")

    # No alias — reads APP_API_KEY (with prefix)
    api_key: str = Field()
```

| Field | Alias | `env_prefix` | Environment Variable |
|-------|-------|-------------|---------------------|
| `db_url` | `"DATABASE_URL"` | `"APP_"` | `DATABASE_URL` |
| `api_key` | None | `"APP_"` | `APP_API_KEY` |
| `host` | None | `"DB_"` | `DB_HOST` |
| `host` | None | `""` (none) | `HOST` |

!!! tip "When to use aliases with prefixes"

    Use aliases when a convention or external tool expects a specific environment variable name that doesn't fit your prefix scheme. For example, many tools expect `DATABASE_URL` — use `alias="DATABASE_URL"` even if your config uses `APP_` prefix.

## No Prefix by Default

If `env_prefix` is not set, no prefix is applied:

```python
class Config(DotEnvConfig):
    # No env_prefix defined
    host: str = Field()  # Reads HOST
    port: int = Field(default=8000)  # Reads PORT
```

## Multiple Config Classes

Prefixes shine when you have multiple config classes in the same application. Each class gets its own namespace:

```python
class DatabaseConfig(DotEnvConfig):
    env_prefix = "DB_"
    host: str = Field()
    port: int = Field(default=5432)


class RedisConfig(DotEnvConfig):
    env_prefix = "REDIS_"
    host: str = Field()
    port: int = Field(default=6379)


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    name: str = Field()
    version: str = Field()


# Each config reads its own prefixed variables
db = DatabaseConfig.load()  # Reads DB_HOST, DB_PORT
redis = RedisConfig.load()  # Reads REDIS_HOST, REDIS_PORT
app = AppConfig.load()  # Reads APP_NAME, APP_VERSION
```

### Complete Multi-Config Example

```python
from pathlib import Path
from dotenvmodel import DotEnvConfig, Field


class DatabaseConfig(DotEnvConfig):
    env_prefix = "DB_"
    host: str = Field()
    port: int = Field(default=5432)
    name: str = Field()
    pool_size: int = Field(default=10, ge=1, le=100)


class RedisConfig(DotEnvConfig):
    env_prefix = "REDIS_"
    host: str = Field()
    port: int = Field(default=6379)
    password: str | None = Field(default=None)
    db: int = Field(default=0, ge=0, le=15)


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    environment: str = Field(default="dev", choices=["dev", "test", "staging", "prod"])
    debug: bool = Field(default=False)
    secret_key: str = Field(min_length=32)

    # External service using alias to override prefix
    api_base_url: str = Field(alias="API_BASE_URL")

    # Regular prefixed field
    port: int = Field(default=8000, ge=1, le=65535)


# Load all configs
# DatabaseConfig reads: DB_HOST, DB_PORT, DB_NAME, DB_POOL_SIZE
# RedisConfig reads: REDIS_HOST, REDIS_PORT, REDIS_PASSWORD, REDIS_DB
# AppConfig reads: APP_ENVIRONMENT, APP_DEBUG, APP_SECRET_KEY, API_BASE_URL (alias), APP_PORT
db_config = DatabaseConfig.load(env="prod")
redis_config = RedisConfig.load(env="prod")
app_config = AppConfig.load(env="prod")
```

!!! note "Prefix and describe()"

    When you use `describe()` or `generate_env_example()`, the output shows the prefixed environment variable names, making it easy for developers to know exactly what to set.

## Strict Unknown-Key Handling

A prefix gives a config class its own namespace, which makes it possible to check that namespace for variables that no field reads — a typo (`APP_PROT` for `APP_PORT`), a leftover after removing a field, or a stale alias. Set the class-level `extra_policy` to opt in:

| `extra_policy` | Behavior |
|----------------|----------|
| `"ignore"` (default) | No scan at all — zero overhead |
| `"warn"` | One deterministic, sorted, values-free warning per load naming every unknown variable, with close declared spellings inline |
| `"forbid"` | One `UnknownFieldError` per unknown variable, aggregated with field errors in `MultipleValidationErrors`, each carrying the close declared spellings |

```python
class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"

    port: int = Field(default=8000)


try:
    AppConfig.load()
except UnknownFieldError as e:
    print(e.env_var_name)  # APP_PROT
```

The rules:

- **The root class's policy governs the whole nested tree.** Loading `AppConfig` above checks every nested class's prefix too, using the nested fields' own env-var names. A nested class's own `extra_policy` applies only when it is loaded directly; nested loads never warn or raise a second time.
- **Recognised names are the declared field-input surface plus any `extra_ignored_vars` entries and `extra_ignored_prefixes` prefixes**: every leaf field's env-var name at every level, including every absolute alias. Dictionary loads also recognise each leaf's Python field name, matching `load_from_dict()`'s documented fallback. A variable used only as a `${VAR}` interpolation reference is not a declared field input and is not exempt unless its exact name is listed in `extra_ignored_vars`, or an `extra_ignored_prefixes` entry at least as specific as the section it sits in covers it; otherwise keep such helper variables outside the checked prefixes or declare a matching field. The root class's `env_selector_var` is exempt because it is load-control configuration rather than a field. A nested class's selector is inert during a parent load, so it is not exempt there; it becomes the root selector when that nested class is loaded directly.
- **Candidate scope** decides which keys are eligible to be reported. A key is in scope when its case-folded spelling starts with one of the tree's non-empty `env_prefix` values — or when the tree is **unscoped**, which has two shapes: it declares no `env_prefix` anywhere, or its empty-prefix root keeps a leaf that reads an unprefixed variable next to prefixed child sections (a mixed root, whose bare namespace has no boundary of its own). An unscoped tree puts every candidate in scope — all keys of a dotfile-only load (`read_environ=False`), the dotfile keys of an `extra_policy_scope = "dotenv"` load, or all keys of a dictionary load (`load_from_dict()`), which the caller's dict bounds — so unrelated names are reported alongside real typos. Under a scoped root, a key outside every declared prefix is invisible to the check, so unrelated process variables cannot trip it; a prefix-less nested class's unprefixed variables likewise sit outside the union and are neither scanned nor reported. The case folding is what makes a mis-cased key (`app_port` under `APP_`) visible to a strict policy; see [Case-Mismatched Keys and Windows](#case-mismatched-keys-and-windows). For loads whose scan includes the process environment (the default `extra_policy_scope = "all"`), that tolerance belongs to prefixed roots only: an empty-prefix root under a strict policy must instead give every leaf prefix scope or a non-empty alias (see [Empty-Prefix Root Containers](#empty-prefix-root-containers) below).
- **Both environment layers are inspected by default**: `os.environ` (when `read_environ=True`) and the merged `.env` files, even when `override` makes only one of them the value source. Set `extra_policy_scope = "dotenv"` to check only the dotfiles (see [Checking Only the Config's Own Dotfiles](#checking-only-the-configs-own-dotfiles) below).
- **Prefix scope is required** when the policy is `warn`/`forbid` and the load reads the process environment into the scan (`read_environ=True` with the default `extra_policy_scope = "all"`): `os.environ` is a shared, unbounded namespace, and without a prefix every unrelated process variable would be reported as unknown. The scope can come from either a non-empty root `env_prefix` or an empty-prefix root container whose leaves all sit under prefixed child sections (see [Empty-Prefix Root Containers](#empty-prefix-root-containers) below). Dotfile-only loads (`read_environ=False`), `extra_policy_scope = "dotenv"` loads, and dictionary loads (`load_from_dict()`, bounded by the caller's dict) need no prefix. The check runs at load time, not class-definition time (so a reusable `StrictBase` mixin can exist without a prefix), and raises `ValueError` before any dotfile I/O when the tree has no prefix scope at all or an unprefixed, unaliased leaf would read a bare variable; the message names `extra_policy_scope='dotenv'` as the way to keep reading the process environment for values.
- **`load_from_dict(validate=False)` performs no unknown-key enforcement**, so a test dict with extra keys loads unchanged.
- **Warnings and errors are values-free**: only names appear, so a secret that happens to sit in an unknown variable never reaches a log line or an exception.
- **Close declared names are suggested**: an unknown key that resembles a declared env-var name is reported with it, as `APP_PROT (did you mean: APP_PORT?)` in the warning and as a `Did you mean:` line on the `UnknownFieldError`. The candidates are the tree's declared field and selector names only, so an `extra_ignored_vars` entry never steers a typo; the matching rules are the ones [Diagnostics](../api-reference/diagnostics.md) documents. No suggestion index is built when a load finds no unknown keys.

### Case-Mismatched Keys and Windows

Prefix scope is compared case-insensitively, so a key's spelling no longer decides whether the strict policy sees it:

```python
class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"

    port: int = Field(default=8000)


# app_port sits inside the APP_ namespace even though its case differs, so the
# policy sees it instead of letting it escape. App_Host is reported the same way.
AppConfig.load_from_dict({"app_port": "9001"})  # UnknownFieldError: app_port
```

Only the scope test folds case. Everything that decides a key is understood stays literal:

- **Declared names are matched exactly.** On POSIX `app_port` is not the variable `load()` reads for a `port` field, so it is reported as unknown — not recognised and not exempted. The value-carrying spelling is still `APP_PORT`.
- **`extra_ignored_vars` and `extra_ignored_prefixes` are matched literally**, exactly as described below; a case-mismatched key needs its own spelling allowlisted. A prefix exemption's specificity is compared on case-folded lengths, so `HTTP_` and `http_` are equally long: an ambient `http_proxy` under a declared `HTTP_` section is exempted by `extra_ignored_prefixes = frozenset({"http_"})`, while a broad `CLOUD_` entry still loses to a declared `CLOUD_AI_` section.

The process environment on POSIX is case-sensitive, so a case-mismatched ambient variable really is a different variable from the one the config reads. When it belongs to something else, the escape hatches are the exact name (`extra_ignored_vars`), the namespace (`extra_ignored_prefixes`), or leaving the ambient environment out of the scan entirely with `extra_policy_scope = "dotenv"` — or `read_environ=False` on the load and the matching arguments on [`find_unknown_env_vars()` and `inspect_env_vars()`](../api-reference/diagnostics.md).

Windows needs one extra step. `os.environ` there is a case-insensitive view that stores keys in uppercase, and `load()` reads through it, so a mixed-case declared name such as `env_prefix = "App_"` resolves an OS-uppercased `APP_HOST`. Before scanning the real process environment, such a key is mapped back to the declared spelling, so the scan recognises exactly what the load reads. That normalisation applies to the implicit process environment only: `.env` keys, `load_from_dict()` keys, and an explicit `environ={...}` mapping stay strictly case-sensitive, so an uppercased key there is still reported even when `os.environ` holds it too.

### Checking Only the Config's Own Dotfiles

The scan and the value sources are separate decisions. `extra_policy_scope` narrows *what `extra_policy` checks*; it never changes what the load reads into fields. That lets an unprefixed config — one whose tree declares no `env_prefix` at all, so it has no boundary an ambient scan could use — enforce a strict policy on the variables it owns in `.env*` while still reading the process environment for values:

```python
class AppConfig(DotEnvConfig):
    extra_policy = "forbid"
    extra_policy_scope = "dotenv"  # check .env* only; still read os.environ

    port: int = Field(default=8000)
    url: str = Field(default="${BASE_URL}/api")


# .env holds PORT=9000 and PORT_TYPO=1
config = AppConfig.load()  # UnknownFieldError: PORT_TYPO
# os.environ still supplies values the dotfiles do not, `${BASE_URL}` still
# resolves from the process environment, `override` still works, and
# `field_sources` still records which layer each value came from.
```

| `extra_policy_scope` | What `extra_policy` checks |
|----------------------|----------------------------|
| `"all"` (default) | The process environment (when `read_environ=True`) and the merged `.env` values |
| `"dotenv"` | The merged `.env` values only — plus the caller's dict keys for `load_from_dict()` |

- **Only the checked sources change.** With `read_environ=True`, process environment values, `override`, `${VAR}` interpolation, and field provenance behave exactly as they do under `"all"`. Ambient keys that happen to match no field are simply not reported.
- **Ambient keys never leak into the scan.** `extra_policy_scope = "dotenv"` is why an unprefixed tree needs no prefix scope for a strict policy: the unbounded process environment is not inspected. A `read_dotfiles=False` load under this scope is therefore a clean no-op — nothing to check, and no disk probe.
- **Unscoped trees are checked in full.** A tree with no boundary of its own — no `env_prefix` anywhere, or a mixed root whose bare leaf reads an unprefixed variable next to prefixed child sections — has no scope to filter by, so under this scope every unrecognised key in the dotfiles is reported: an unprefixed typo like `DEBG` and a child section's typo like `DB_TYPO` alike, plus any unrelated key the dotfiles carry. That is what makes a mixed root usable under a strict policy: an ambient scan rejects it for lack of a boundary, while its own dotfiles and a `load_from_dict()` dict are bounded by the config and the caller.
- **Dictionary loads are unchanged.** `load_from_dict()` checks the caller's own dict keys under either scope, because that dict is a bounded candidate set rather than an ambient namespace; `validate=False` still opts out.
- **The root class owns it.** The setting on the class you load governs its whole nested tree; a nested section's own `extra_policy_scope` is inert until that section is loaded directly, exactly like `extra_policy`.
- **It is validated at class-definition time**, like the other knobs: any value other than `"all"` or `"dotenv"` — including a non-`str` or an unhashable value from a reused mixin — raises `TypeError` where the class is defined, even when `extra_policy = "ignore"`.
- **Diagnostics do not read it.** `find_unknown_env_vars()` and `inspect_env_vars()` use their own `read_environ` / `read_dotfiles` arguments, so pass `read_environ=False` to leave the ambient environment out of a pre-flight check.

### Checking Several Configs at Once

A strict policy is per config class, so when sibling scopes overlap, loading one config in isolation can report another's variables as unknown. For an application composed of several config classes over the same `.env` files or process environment, check the whole set before loading anything:

```python
from dotenvmodel import find_unknown_env_vars

for unknown in find_unknown_env_vars([AppConfig, DatabaseConfig, RedisConfig], env="prod"):
    print(unknown.name, unknown.sources, unknown.suggestions)
```

`find_unknown_env_vars()` applies exactly these rules to the union of the given trees: a variable any sibling reads or exempts is recognised, and only a key no class reads is reported, with the source(s) it came from and typo suggestions drawn from the declared names. It uses the same matching engine as the load-time `extra_policy` check, so a pre-flight scan and a later load of the same schema suggest the same spellings. Suggestions compare a variable's suffix after its own declared `env_prefix` is stripped, so a prefix shared by many declared names cannot make unrelated suffixes look alike, and a more specific nested prefix is never retried under a shorter ancestor prefix. `inspect_env_vars()` runs the same scan and returns the full names-only report, including the `recognized` and `ignored` buckets; pass `include_ignored_in_suggestions=True` to let a typo suggest an exact `extra_ignored_vars` entry. The combined scope is the union of the trees' prefixes — unless any tree is unscoped (it declares no prefix, or mixes an empty root prefix with an unprefixed leaf), in which case the scan sees every candidate so that tree's bare keys are never hidden. Both functions enforce the same prefix-scope requirement per root whenever they read the unbounded process environment. See [Diagnostics](../api-reference/diagnostics.md).

### Empty-Prefix Root Containers

The root class itself does not need a prefix. A common shape is an empty-prefix root container whose fields are all nested sections with their own `env_prefix`:

```python
class DatabaseConfig(DotEnvConfig):
    env_prefix = "DB_"
    host: str = Field(default="localhost")
    port: int = Field(default=5432)


class CacheConfig(DotEnvConfig):
    env_prefix = "CACHE_"
    ttl: int = Field(default=60)


class AppConfig(DotEnvConfig):
    env_prefix = ""  # container only — prefix scope comes from the child sections
    extra_policy = "forbid"

    db: DatabaseConfig = Field(default_factory=DatabaseConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)


# Reads DB_HOST, DB_PORT, CACHE_TTL; ambient variables like PATH are invisible
config = AppConfig.load()
```

With `warn`/`forbid` and a scan that reads the process environment (`read_environ=True` with the default `extra_policy_scope = "all"`), an empty-prefix root loads only when **every leaf field in the tree reads a prefixed variable or declares a non-empty alias**. At least one non-empty child `env_prefix` is still required; an alias-only root is rejected. Optional (`Nested | None`) sections are part of that tree: their leaves' prefixes supply scope exactly like a plain section's, even while the section itself stays inactive. On an empty-prefix root, a leaf with an absolute `alias="EXPLICIT_FLAG"` is fine; `alias=""` is not — it counts as no alias, leaving the leaf unprefixed. If any leaf would read an unprefixed variable, `load()` / `reload()` raise a `ValueError` naming the dotted field paths before any dotfile I/O.

Those requirements bound the *ambient* scan only. A dotfile-only load (`read_environ=False`) and an `extra_policy_scope = "dotenv"` load accept a mixed root — an empty-prefix root with a bare leaf plus prefixed child sections — because their candidates are config-owned or caller-supplied rather than the shared process environment. Such a root is unscoped, so the check reports every unrecognised candidate in the checked source: a bare typo like `DEBG` and a child section's typo like `DB_TYPO` alike, plus any unrelated key the dotfiles carry (see [Checking Only the Config's Own Dotfiles](#checking-only-the-configs-own-dotfiles) above).

The difference from a prefixed root is scope, not leniency. A root with `env_prefix = "APP_"` brings its own boundary: the candidate scope is the union of every non-empty prefix in the tree, so a prefix-less nested class's unprefixed variables sit outside it and are never scanned. An empty-prefix root has no boundary of its own, so a strict policy that scans the process environment requires every leaf to bring one — a child `env_prefix` or a non-empty alias — so no leaf resolves a bare ambient name like `HOST` from its field name alone. An alias is taken exactly as written, so `alias="HOST"` does read ambient `HOST`: a deliberate absolute name, not an accident of field naming.

### Exempting Known Variables

An application that shares its prefix with variables the config model does not own — orchestration flags, runtime toggles, `${VAR}` interpolation helpers — can name them exactly in the class-level `extra_ignored_vars`:

```python
class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"
    extra_ignored_vars = frozenset({"APP_LEGACY_FLAG", "APP_BASE_URL"})

    port: int = Field(default=8000)
    url: str = Field(default="${APP_BASE_URL}/api")
```

- **Matching is exact, full, and case-sensitive**: entries are taken as written, with no automatic prefixing, globbing, stripping, or case folding. `APP_LEGACY_FLAG` does not exempt `APP_legacy_flag`.
- **Inheritance follows normal class override rules**: omit the setting to inherit it, redeclare `frozenset()` to clear it, or extend the inherited allowlist with `Base.extra_ignored_vars | frozenset({...})`.
- **Nested sections contribute their allowlists**: a nested config's `extra_ignored_vars` joins the root load's recognised names, so it can exempt a variable in its own prefix. This includes optional (`Nested | None`) sections: they are walked like plain sections, so their allowlists apply whether or not the section ends up active.
- **The declaration is validated at class-definition time, even when `extra_policy="ignore"`**: it must be a `frozenset` of non-empty, non-whitespace strings. A non-`frozenset` container, a non-`str` entry, or a blank entry raises `TypeError` or `ValueError` where the class is defined.
- **Harmless cases stay harmless**: entries outside every checked prefix, entries absent from the environment, and entries that overlap a real field's env var do not change loading — the real field still loads normally. Exempting names never relaxes the prefix-scope requirement above.
- **`extra_ignored_vars` and `extra_ignored_prefixes` are configuration, not fields**: neither appears in `get_fields()`, `env_var_names()`, `env_prefixes()`, `describe()`, or `generate_env_example()`.

A reusable mixin can carry both the policy and its allowlist, leaving subclasses to supply only the prefix:

```python
class StrictBase(DotEnvConfig):
    """Reusable policy; subclasses supply the prefix."""

    extra_policy = "forbid"
    extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
    extra_ignored_prefixes = frozenset({"APP_OTEL_"})


class AppConfig(StrictBase):
    env_prefix = "APP_"
    port: int = Field(default=8000)
```

#### Exempting a Whole Namespace

When the shared namespace belongs to a third-party or sibling subsystem rather than to a few named variables — an observability SDK's `APP_OTEL_*`, a feature-flag service's `APP_FEATURE_*` — listing every variable one by one does not scale. Declare the prefix instead:

```python
class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"
    extra_ignored_prefixes = frozenset({"APP_OTEL_", "APP_FEATURE_"})

    port: int = Field(default=8000)
```

- **Matching is a literal, case-sensitive prefix test subject to longest-prefix specificity**: an entry matches a candidate when `candidate.startswith(entry)`, and exempts it only when that entry is at least as long, measured in case-folded characters, as the longest declared `env_prefix` the candidate also matches (see below). There is no globbing, case folding, or automatic composition with `env_prefix`, so declare the whole name it starts with (`"APP_OTEL_"`, including the trailing separator). `APP_OTEL*` matches nothing and `app_otel_` exempts no real variable.
- **The most specific declared prefix wins**: an entry exempts a candidate only when it is at least as long, measured in case-folded characters, as the most specific `env_prefix` the candidate also matches. A tie exempts — `"APP_OTEL_"` under `APP_` exempts `APP_OTEL_*`, and an entry equal to `env_prefix` exempts that whole namespace — but a shorter stem never hides a more-specific declared section, which is what stops a broad `"APP_"` or `"CLOUD_"` entry from silencing typos inside a declared `APP_DB_` or `CLOUD_AI_` section. To exempt variables under the nested section, declare that section's prefix (`"APP_DB_"`) or a longer one beneath it (`"APP_DB_OTEL_"`). The rule applies identically to entries accumulated from nested classes and to `extra_ignored_prefixes=` passed to [`find_unknown_env_vars()` or `inspect_env_vars()`](../api-reference/diagnostics.md), which compare them against every prefix the scanned trees declare:

```python
class DatabaseConfig(DotEnvConfig):
    env_prefix = "APP_DB_"
    host: str = Field(default="localhost")


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"
    extra_ignored_prefixes = frozenset({"APP_"})  # covers APP_*, not the APP_DB_ section
    db: DatabaseConfig = Field(default_factory=DatabaseConfig)


AppConfig.load_from_dict({"APP_LEGACY_FLAG": "on"})  # exempt: nothing beyond APP_ matches
AppConfig.load_from_dict({"APP_DB_HOTS": "db"})  # UnknownFieldError: APP_DB_ is more specific
```

- **Include the separator** unless you deliberately mean a shorter stem: `"APP_OTEL"` also exempts `APP_OTELTRACE`, and an entry equal to `env_prefix` exempts the entire namespace unless a nested section is more specific (see above).
- **The same inheritance and nesting rules apply**: omit the setting to inherit it, redeclare `frozenset()` to clear it, extend it with `Base.extra_ignored_prefixes | frozenset({...})`, and let nested sections contribute their own entries to the root load's scan. Optional (`Nested | None`) sections contribute like plain ones.
- **Validation is identical to `extra_ignored_vars`** and runs at class-definition time even when `extra_policy="ignore"`: a `frozenset` of non-empty, non-whitespace strings, or `TypeError`/`ValueError` where the class is defined.
- **A prefix exemption is not a namespace declaration.** It only narrows the scan, so it never supplies the prefix scope a strict policy requires on a process-environment load, and it never appears in `env_prefixes()`:

```python
class Strict(DotEnvConfig):
    extra_policy = "forbid"
    extra_ignored_prefixes = frozenset({"APP_OTEL_"})  # no env_prefix anywhere

    port: int = Field(default=8000)


Strict.load()  # ValueError: Strict sets extra_policy='forbid' but has no env_prefix
```

That message — and the one for unprefixed leaves on an empty-prefix root — also names `extra_policy_scope='dotenv'` as the way to keep `read_environ=True` and check only the dotfiles. That hint belongs to a strict `load()` / `reload()`; `find_unknown_env_vars()` raises the same base message without it, because its sources are its own arguments.

## See Also

- [DotEnvConfig API Reference](../api-reference/config.md) — `env_prefix`, `env_selector_var`, `extra_policy`, `extra_policy_scope`, `extra_ignored_vars`, and `extra_ignored_prefixes` attributes, `load()`, `load_from_dict()`
- [Diagnostics](../api-reference/diagnostics.md) — `find_unknown_env_vars()` and `inspect_env_vars()` check several config classes at once with the same rules
- [Error Handling](error-handling.md) — `UnknownFieldError` and the rest of the exception hierarchy
- [Field Definitions](fields.md) — `Field()` and `alias` parameter
- [Configuration Documentation](configuration-docs.md) — `describe()` shows prefixed env var names
