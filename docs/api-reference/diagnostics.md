# Diagnostics

Multi-config namespace diagnostics: report the environment variables no config
class reads, before they trip a strict [`extra_policy`](../guides/prefixes.md#strict-unknown-key-handling)
or silently go stale.

```python
from dotenvmodel import find_unknown_env_vars

for unknown in find_unknown_env_vars([AppConfig, WorkerConfig]):
    print(unknown.name, unknown.sources, unknown.suggestions)
```

`find_unknown_env_vars()` scans the process environment and the `.env` cascade
once for a whole set of config classes, so a variable belonging to any sibling
class is recognised instead of being reported by another class's
`extra_policy="forbid"`. The classification is the same engine `extra_policy`
uses — declared field names (aliases included), root `env_selector_var` names,
and every class's `extra_ignored_vars` / `extra_ignored_prefixes` — so the scan
and a strict load cannot disagree.

## Report

Each `UnknownEnvVar` carries:

| Attribute | Description |
|---|---|
| `name` | The variable name, exactly as spelled in its source |
| `sources` | Every source it was found in: `("dotenv",)`, `("environ",)`, or `("dotenv", "environ")` |
| `suggestions` | Up to three close matches among the scanned schemas' declared env-var names and root selectors, compared with the variable's own declared `env_prefix` stripped so a shared prefix stem cannot make unrelated suffixes look alike |

Reports are sorted by name. Scanned source values are never returned or
logged, and dotfile values are not interpolated: dotfiles are parsed with
interpolation off, so a `${SECRET}` reference in a scanned file is not resolved.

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
dotfiles, but this function always checks the sources its arguments select, so
`read_environ=False` is the equivalent control.

## Fail-fast validation

All argument validation happens before any dotfile is read: non-`bool`
`include_suggestions`, bare `str`/`bytes`/`bytearray` ignore iterables, blank
ignore entries, a non-`str`-keyed `environ` (`os.environb` is rejected),
non-`DotEnvConfig` entries in `configs`, cyclic config trees, conflicting
`env_selector_var` settings without an explicit `env` when the scan reads the
dotfile cascade, and the `read_dotfiles=False` + `dotenv_layer` /
`read_environ=False` + `environ` contradictions raise `TypeError` or
`ValueError`. An empty `configs` iterable returns `[]` without touching the
filesystem.

## API Reference

::: dotenvmodel.diagnostics

## See Also

- [Environment Prefixes](../guides/prefixes.md#strict-unknown-key-handling) — the same unknown-key rules at load time
- [Error Handling](../guides/error-handling.md#unknownfielderror) — `UnknownFieldError` and `extra_policy="forbid"`
- [Loading Configuration](../guides/loading.md#checking-for-unknown-variables-before-load) — pre-flight checks next to `load()`
