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
for a whole set of config classes and returns a names-only `EnvScanReport`, so a
variable belonging to any sibling class is recognised instead of being reported
by another class's `extra_policy="forbid"`. `find_unknown_env_vars()` is the
unknown-only projection of the same scan: it takes the identical arguments and
returns `list(report.unknown)` from one schema walk and one source read.

The classification is the same engine `extra_policy` uses — declared field
names (aliases included), root `env_selector_var` names, and every class's
`extra_ignored_vars` / `extra_ignored_prefixes` — so the report and a strict
load cannot disagree.

## Report

`EnvScanReport` holds three tuples. Each is sorted, unique, and names-only, and
the three buckets are pairwise disjoint:

| Attribute | Description |
|---|---|
| `recognized` | Names present in a scanned source that some scanned class reads: every leaf field's env-var name (aliases included) and the root classes' `env_selector_var` names |
| `ignored` | Names no field reads but an exact or prefix exemption allowlists, from the classes or the caller's `extra_ignored_vars` / `extra_ignored_prefixes` |
| `unknown` | Names none of the scanned classes reads or exempts, identical to `find_unknown_env_vars()`'s result |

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
compared by full name. A prefixed variable also draws from the unprefixed names
(absolute aliases, bare fields, and root selectors), and a more specific nested
prefix is never retried under a shorter ancestor prefix.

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
report holds only the three tuples of names and their `UnknownEnvVar` records:
no source mapping, `DotenvLayer`, `LoadParams`, schema, or config class is
attached to it.

The one honest caveat: reading a dotfile still lets the underlying parser walk
the file text, so this is a names-only API contract, not a guarantee that no
byte of a dotfile value is ever parsed.

## Fail-fast validation

All argument validation happens before any dotfile is read: non-`bool`
`include_suggestions` / `include_ignored_in_suggestions`,
`include_ignored_in_suggestions=True` with `include_suggestions=False`, bare
`str`/`bytes`/`bytearray` ignore iterables, blank ignore entries, a
non-`str`-keyed `environ` (`os.environb` is rejected), non-`DotEnvConfig`
entries in `configs`, cyclic config trees, conflicting `env_selector_var`
settings without an explicit `env` when the scan reads the dotfile cascade, and
the `read_dotfiles=False` + `dotenv_layer` / `read_environ=False` + `environ`
contradictions raise `TypeError` or `ValueError`. An empty `configs` iterable
returns `EnvScanReport()` (and `[]` from `find_unknown_env_vars()`) without
touching the filesystem.

## API Reference

::: dotenvmodel.diagnostics

## See Also

- [Environment Prefixes](../guides/prefixes.md#strict-unknown-key-handling) — the same unknown-key rules at load time
- [Error Handling](../guides/error-handling.md#unknownfielderror) — `UnknownFieldError` and `extra_policy="forbid"`
- [Loading Configuration](../guides/loading.md#checking-for-unknown-variables-before-load) — pre-flight checks next to `load()`
