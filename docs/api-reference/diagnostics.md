# Diagnostics

Multi-config namespace diagnostics: classify a deployment's environment
variables against the config classes that read them, before a typo trips a
strict [`extra_policy`](../guides/prefixes.md#strict-unknown-key-handling) or a
stale key silently goes unnoticed.

```python
from dotenvmodel import inspect_env_vars

report = inspect_env_vars([AppConfig, WorkerConfig])
print(report.recognized)  # names the configs read
print(report.ignored)  # names an allowlist exempts
for unknown in report.unknown:
    print(unknown.name, unknown.sources, unknown.suggestions)
```

`inspect_env_vars()` scans the process environment and the `.env` cascade once
for a whole set of config classes and returns a value-free `EnvScanReport`
partitioning every in-scope candidate variable, so a variable belonging to any
sibling class is recognised instead of being reported by another class's
`extra_policy="forbid"`. `find_unknown_env_vars()` is the unknown-only
projection of the same scan: it takes the identical arguments and returns
`list(report.unknown)` from one schema walk and one source read.

Pass an already-resolved [`LoadParams`][dotenvmodel.loading.LoadParams]
record as `params=`, typically `config.loaded_with()` or
`resolve_load_params(..., env_selector_var=Config.env_selector_var)`, to
reuse the environment, directory, and source knobs an earlier call settled.
When `env=` is omitted, a bare `resolve_load_params()` ignores class-level
`env_selector_var` selectors and reads `ENV`, so prefer `config.loaded_with()`
or pass `env_selector_var=` explicitly when a class declares a custom
selector. An explicit non-`None` keyword still wins over the record. A
supplied record settles the environment outright, so the scan never consults
ambient `ENV`, a class's `env_selector_var`, or any `DOTENV_*` variable:
classes with differing selectors do not conflict, and a malformed ambient knob
cannot change the result or log a warning. A supplied `dotenv_layer=` or
`environ=` still promotes the corresponding `read_dotfiles` / `read_environ`
setting to `True`, exactly as it does without a record.

The classification is the same engine `extra_policy` uses — declared field
names (aliases included), root `env_selector_var` names, and every class's
`extra_ignored_vars` / `extra_ignored_prefixes` — so the report and a strict
load cannot disagree.

## Report

`EnvScanReport` is a value-free partition of every **in-scope** candidate
variable a scan inspected. Out-of-scope variables (keys belonging to unrelated
namespaces outside the scanned trees' declared prefixes and unscoped names) are
omitted, so `recognized`, `ignored`, and `unknown` are sorted, unique, and
pairwise disjoint over every in-scope candidate: `recognized` and `ignored` are
tuples of variable names, while `unknown` is a tuple of `UnknownEnvVar` records
containing names, sources, and suggested names, never values. The `sources`
mapping attributes every one of those names to the scanned source(s) it was
found in.

| Attribute | Description |
|---|---|
| `recognized` | Sorted tuple of variable names present in a scanned source that some scanned class reads: every leaf field's env-var name (aliases included) and the root classes' `env_selector_var` names. On Windows (`os.name == "nt"`), an ambient `os.environ` key is recorded under the declared spelling(s) it backs rather than its OS-uppercased source spelling |
| `ignored` | Sorted tuple of in-scope variable names no field reads but an exact or prefix exemption allowlists, from the classes or the caller's `extra_ignored_vars` / `extra_ignored_prefixes` |
| `unknown` | Sorted tuple of `UnknownEnvVar` records for the in-scope variables none of the scanned classes reads or exempts, identical to `find_unknown_env_vars()`'s result |
| `sources` | Read-only mapping from every in-scope variable name to the scanned source(s) it was found in, in canonical order: `("dotenv",)`, `("environ",)`, or `("dotenv", "environ")`. Its keys are exactly the names in `recognized`, `ignored`, and `unknown`, in the same sorted order and the same spellings, and it never holds an out-of-scope name or a value. A dict passed to the constructor is snapshotted, so later mutations of the caller's dict are not visible, and item assignment on the mapping raises `TypeError` |

Each `UnknownEnvVar` in the `unknown` bucket carries:

| Attribute | Description |
|---|---|
| `name` | The variable name, exactly as spelled in its source |
| `sources` | Every source it was found in: `("dotenv",)`, `("environ",)`, or `("dotenv", "environ")` |
| `suggestions` | Up to three close matches among the scanned schemas' declared env-var names and root selectors, compared with the variable's own declared `env_prefix` stripped so a shared prefix stem cannot make unrelated suffixes look alike |

## Suggestions

Suggestions compare a variable's suffix after its own declared `env_prefix` is
stripped, so a prefix shared by many declared names cannot inflate the match.
A variable that matches no declared prefix — including a misspelled prefix — is
compared by full name. A prefixed variable also draws from unprefixed names —
names that match none of the scanned trees' declared `env_prefix` values (such
as bare fields, root selectors, and absolute aliases outside any scanned
prefix). A more specific nested prefix is never retried under a shorter
ancestor prefix; longest-prefix stripping intentionally trades cross-prefix
recall (for example, a key under `APP_` compared against a field under
`APP_TELEMETRY_`) for higher precision.

By default the pool is the scanned trees' declared env-var names, including any
root selector a class declares explicitly. Pass
`include_ignored_in_suggestions=True` to add every exact `extra_ignored_vars`
name declared by the scanned classes or passed to the call, whether or not it
is currently set. Declared names still rank ahead of ignored ones that share
their comparison key — two names whose folded suffix is the same, such as
`APP_PORT` and `APP_Port`. Between two different keys the similarity score
decides, and an exact score tie is ordered by `difflib`, so suggestion order
across distinct keys is not part of the contract.
Prefix exemptions are never suggested, because they do not name a complete
variable. The flag only widens the suggestion pool: membership in
`recognized`, `ignored`, and `unknown` is unchanged. It requires
`include_suggestions=True`; the contradiction raises `ValueError` before any
dotfile is read.

## Scope

The combined candidate scope is the union of the scanned trees' prefixes unless
**any** scanned tree is unscoped. A tree is unscoped when it declares no
non-empty `env_prefix` anywhere, or when its empty-prefix root mixes a leaf that
reads an unprefixed variable with prefixed child sections. The scan then sees
every candidate, so an unscoped sibling's unknown keys are never hidden by a
prefixed one.

When the scan reads the unbounded ambient process environment (the default),
every scanned root must bring its own prefix scope, exactly as a strict
`extra_policy` load requires. Pass an explicit `environ` mapping, or
`read_environ=False`, to scan a caller-bounded source instead. The classes'
`extra_policy_scope` does not apply here: a load can narrow its own scan to the
dotfiles, but these functions always check the sources their arguments select,
so `read_environ=False` is the equivalent control.

## Secrecy

Scanned source values are never returned, logged, or retained. Classification
and suggestion logic iterate variable names only. Dotfiles are parsed with
interpolation off, so a `${SECRET}` reference in a scanned file is reported by
name and is never resolved, and the report's `repr` contains no values. The
report holds only the three buckets (`recognized` and `ignored` tuples of
variable names and `unknown` `UnknownEnvVar` records) and their per-name
`sources` attribution: no `DotenvLayer`, `LoadParams`, schema, or config class
is attached to it. The attribution stores variable names and source labels,
never source values.

Two caveats follow from reading dotfiles via
`read_env_files(..., interpolate=False)`:

- Reading a dotfile still lets the underlying parser walk the file text, so
  this is a value-free API contract, not a guarantee that no byte of a dotfile
  value is ever parsed.
- `OSError` and invalid-UTF-8 `UnicodeDecodeError` propagate directly from
  `read_env_files(..., interpolate=False)`. Because `UnicodeDecodeError.object`
  holds the raw file bytes, callers that serialize exception objects for
  untrusted or non-UTF-8 files should avoid logging `repr(exc)` or pass a
  pre-parsed `dotenv_layer` / `read_dotfiles=False`.

## Fail-fast validation

All argument validation happens before any dotfile is read: non-`bool`
`include_suggestions` / `include_ignored_in_suggestions`, a load knob
(`override`, `read_dotfiles`, `read_environ`, `load_local`) that is neither a
`bool` nor `None`, `include_ignored_in_suggestions=True` with
`include_suggestions=False`, bare `str`/`bytes`/`bytearray` ignore iterables,
blank ignore entries, a `params` that is not a `LoadParams` record or has a
boolean field that is neither a `bool` nor `None` (both raise `TypeError` even
when `configs` is empty), a non-`str`-keyed `environ`
(`os.environb` is rejected),
non-`DotEnvConfig` entries in `configs`, cyclic config trees, conflicting
`env_selector_var` settings without an explicit `env` or a supplied record when
the scan reads the dotfile cascade, and the `read_dotfiles=False` +
`dotenv_layer` / `read_environ=False` + `environ` contradictions raise
`TypeError` or `ValueError`. When `configs` is non-empty, both an invalid
recorded `env` and a hand-built `LoadParams` record that still has unresolved
(`None`) fields after applying explicit keyword overrides and `dotenv_layer` /
`environ` promotions raise `ValueError` before the per-root scope checks and
before any dotfile is read, while a valid explicit override replaces the
offending field. An empty `configs` iterable returns `EnvScanReport()` (and
`[]` from `find_unknown_env_vars()`) without touching the filesystem or checking
whether a `LoadParams` record's fields are resolved. Boolean fields and explicit
load knobs are still type-checked before that return; unresolved (`None`) fields
are checked only when `configs` is non-empty.

## API Reference

::: dotenvmodel.diagnostics

## See Also

- [Environment Prefixes](../guides/prefixes.md#strict-unknown-key-handling) — the same unknown-key rules at load time
- [Error Handling](../guides/error-handling.md#unknownfielderror) — `UnknownFieldError` and `extra_policy="forbid"`
- [Loading Configuration](../guides/loading.md#checking-for-unknown-variables-before-load) — pre-flight checks next to `load()`
