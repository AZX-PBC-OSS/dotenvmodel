# Security Policy

## Reporting a Vulnerability

We take security vulnerabilities seriously. If you discover a security vulnerability in dotenvmodel, please report it responsibly.

**Do NOT open a public GitHub issue for security vulnerabilities.**

Instead, please use [GitHub Security Advisories](https://github.com/AZX-PBC-OSS/dotenvmodel/security/advisories/new) to report vulnerabilities privately.

## Response Timeline

- **Acknowledgment:** Within 48 hours
- **Initial Assessment:** Within 5 business days
- **Fix or Mitigation:** Depends on severity, typically within 30 days for high-severity issues

## Scope

This policy covers the dotenvmodel Python package and its CI/CD pipeline. Vulnerabilities in third-party dependencies should be reported to their respective maintainers.

## Disclosure

We follow coordinated disclosure. Once a fix is released, we will publish a GitHub Security Advisory with credit to the reporter (unless they prefer to remain anonymous).

## Secret-Handling Boundary

dotenvmodel masks secrets on the common display and error paths for `SecretStr` fields, DSN-typed fields, `Enum` and `Literal` types whose members wrap `SecretStr` or DSN values, collection fields whose declared type holds any of them (`list[SecretStr]`, `dict[str, PostgresDsn]`, `list[CredEnum]`, nested generics included), and fields declared with `Field(sensitive=True)`:

- constraint, sensitive plain-field coercion, and validator-hook errors — the reported `value`, the message, and the `__cause__`/`__context__` chain; constraint and coercion errors on DSN-formatted fields retain their existing URL-password redaction and diagnostics, while validator-hook failures report the shared mask,
- `Json[...]` parse and root-shape failures: for a non-sensitive field `value` is `None` and the message keeps only the parser's position or the expected container; for a sensitive field (`Field(sensitive=True)`) `value` is the shared mask and the message is the generic redaction text. In both cases the raw payload (which may hold service-account credentials) is never attached to the exception or its chain,
- `repr(config)` and a sensitive literal default in `repr(FieldInfo)`,
- `describe()` (table, markdown, JSON, and HTML) and `generate_env_example()`.

The guarantee is per surface for DSN types. On `repr(config)` and load-time error `value`/message, `sensitive=True` adds no full-value masking to a DSN field: what applies there is the DSN type's own URL redaction — userinfo, query-string, and fragment credentials render as `***` — plus masked `value` (`SecretStr('**********')`) with the scheme/host diagnostic on a coercion error. That redaction does not cover a credential in the URL *path* (a webhook token such as `https://hooks.example.com/services/T00/B00/XXXXXXXX`) or a value that is not URL-shaped at all. On the documentation and metadata surfaces — `describe()`, `generate_env_example()`, `repr(FieldInfo)` — `sensitive=True` does fully mask a DSN default (`<secret>`, `# KEY=your_secret_here`, `default=<secret>`). The generated-documentation surfaces also exempt an exactly empty default: `""` carries no credentials, so `describe()` and `generate_env_example()` render it unmasked (`""`, `# KEY=""`) while `repr(FieldInfo)` still shows `default=<secret>`; a whitespace-only default (`"   "`) does carry secret material and stays masked. Use `SecretStr` (or a plain `str` with `sensitive=True`) when the secret is not the userinfo password.

Declaring `Field(sensitive=True)` on a nested `DotEnvConfig` section container extends the same masking to every leaf it owns, at any depth, rather than to the container alone. Those leaves mask load, reload, and override errors, render masked in `repr()` at every level, and yield their plaintext through `iter_sensitive_values()`. `iter_fields()` marks their resolved sensitivity, while `describe()`, `describe_fields()`, and `generate_env_example()` redact their display values. A section instance extracted from such a mount (`config.creds`) keeps the mount's sensitivity for its own `repr()`, `iter_sensitive_values()`, `reload()`, and `with_overrides()`, including after it is assigned under a non-sensitive field of another config, and that sensitivity is monotonic: a child cannot be cleared back to readable. The same class mounted publicly elsewhere, or loaded on its own, stays unmasked. An inactive optional sensitive section returns an owned copy of the instance its `default=` or `default_factory=` resolves, so a shared singleton is marked on the copy and never mutated in place. These schema-only owned copies do not run `__init__` or copy custom attributes outside the schema, so custom `__del__` hooks on such section classes should guard attribute access. Under Pydantic, JSON serialization of such an extracted or grafted instance fails closed with a `PydanticSerializationError` that names only its class, while Python-mode dumps keep returning live values. Validation schemas for a sensitive nested mount omit `Literal` and `Enum` member values from the section's own declared leaf annotations (including inside unions, `Annotated`, and generic collections); external nested Pydantic `BaseModel` schemas referenced by a leaf are not rewritten.

Masking is a display guarantee, not a container. The runtime value is unchanged and stays readable to your code. The following are **outside** the guarantee and are the caller's responsibility to mitigate:

- **Sensitive validator `safe_message=True`.** A hook on a sensitive field can opt in to surfacing its own `error_msg` on a freshly reconstructed, value-masked error. That text is author-supplied and the library cannot inspect it: only opt in when it cannot embed the secret, a URL password, or any other sensitive material.
- **`dict()`.** `DotEnvConfig.dict()` returns the live field values. A `sensitive=True` field declared as a plain type therefore appears there in cleartext; mask or omit it before serializing or logging the result.
- **`iter_sensitive_values()`.** `DotEnvConfig.iter_sensitive_values()` intentionally returns plaintext secret strings so callers can seed a log scrubber or redaction filter. Feed the yielded strings straight into your scrubber and never log, persist, or embed them in error messages.
- **`post_load()`.** The hook receives real values and may derive, store, or interpolate them. The library does not inspect what the hook produces, including any `value` or `error_msg` you return, or exception text the hook raises.
- **Inherited `sensitive=True` after redeclaration.** A subclass that inherits a sensitive field keeps the masking, but redeclaring that field with a fresh `Field(...)` resets `sensitive` to `False` unless you pass `sensitive=True` again. Re-declaring to change another parameter silently re-exposes the value on every display and error surface.
- **Traceback frame locals.** When a load-time error is raised, library internals hold the raw env value in local variables (e.g. `raw_value` in `_process_field`); validator-hook errors additionally hold the coerced value in `_run_field_validator`/`_run_sensitive_validator` frame locals. The merged dotfile layer is in the same boat: `DotenvLayer.__repr__` is masked (key names and counts only), but a layer reference in frame locals (`dotenv_layer` in `_load_fields`) hands the `values` dict itself — every merged value in cleartext, including process-env values pulled in via `${VAR}` interpolation — to locals-capturing tools. Error-reporting tools that capture locals will record these — Sentry with `include_locals=True`, `pytest --showlocals`, or rich tracebacks. Do not enable local capture for processes that load configs containing secrets.
- **`FieldInfo` attributes other than a literal default.** `Field(metadata=...)` is never rendered in `describe()`, `.env.example`, `repr(FieldInfo)`, or `repr(FieldSpec)`. For all other attributes, `FieldInfo.__repr__` masks a `sensitive=True` field's literal default and non-empty `choices`, and `SecretStr`/DSN default instances mask themselves, but `description`, `regex`, and `alias` are printed verbatim, as are all other rendered attributes of a field not declared `sensitive=True` (because `FieldInfo` carries no declared type). A plain-string default or plain-string `choices` entry on a `SecretStr`/DSN field is therefore visible in `repr(FieldInfo)` unless the field sets `sensitive=True`. Do not put secrets in field attributes. `get_fields()` and `iter_fields()` return isolated `FieldInfo` snapshots: built-in containers (the literal default, `choices`, nested metadata containers, validator lists) are copied, literal defaults follow their existing deep-copy contract, and opaque metadata values, opaque choice entries, and validator callables are shared references that must be treated as read-only; mutating a shared opaque object can still affect matching, rendering, or loading where it is read. Mutating copied snapshot containers or snapshot attributes cannot alter the class schema, loading, redaction, `describe()`, or generated `.env.example`.
- **`Json[...]` inner types.** `Json[...]` inner type arguments (e.g., `Json[list[SecretStr]]`) are not inspected automatically for sensitivity; declare `Field(sensitive=True)` on any JSON field that may hold secrets.

## Recorded Load Overrides

`load(..., overrides=...)`, `reload(..., overrides=...)`, and `with_overrides()` keep a private snapshot of the override tree they applied so a bare `reload()` can replay it. The snapshot retains caller-supplied values in their original Python form rather than a schema-masked representation — a plain `str` passed for a `sensitive=True` field is one example — so it has its own boundaries:

- **No value rendering by the snapshot.** `repr()` of the snapshot lists field paths only (`_RecordedOverrides(db.port, token)`), so rendering that snapshot in an error report, debugger, or log line does not expose its retained values. The containing instance's `__dict__` is not value-free: its fields still hold the applied values.
- **Caller mutation is isolated.** The snapshot deep-copies the tree at capture time, so mutating the mapping or a nested container you passed to `load()`/`reload()` afterwards does not change what a later `reload()` replays.
- **Pickling is refused while overrides are recorded.** `pickle.dumps(config)` raises `TypeError` for a config that has non-empty recorded overrides, so those values cannot be silently serialized into a cache, a task queue, or a log. Call `reload(overrides={})` to clear the snapshot. Without recorded overrides (including after `load(overrides={})`), this guard does not apply; existing type-specific restrictions such as `SecretStr`'s pickle guard are unchanged.

The guarantee is on the snapshot, not on the values themselves: they are ordinary Python objects held in memory, `_RecordedOverrides` and its replay accessor are private rather than public API, and the same frame-locals caveat above applies while a load runs.
