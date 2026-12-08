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

dotenvmodel masks secrets on the common display and error paths for `SecretStr` fields, DSN-typed fields, and fields declared with `Field(sensitive=True)`:

- constraint, sensitive plain-field coercion, and validator-hook errors — the reported `value`, the message, and the `__cause__`/`__context__` chain; DSN-formatted errors retain their existing URL-password redaction and diagnostics,
- `repr(config)` and a sensitive literal default in `repr(FieldInfo)`,
- `describe()` (table, markdown, JSON, and HTML) and `generate_env_example()`.

Masking is a display guarantee, not a container. The runtime value is unchanged and stays readable to your code. The following are **outside** the guarantee and are the caller's responsibility to mitigate:

- **`dict()`.** `DotEnvConfig.dict()` returns the live field values. A `sensitive=True` field declared as a plain type therefore appears there in cleartext; mask or omit it before serializing or logging the result.
- **`post_load()`.** The hook receives real values and may derive, store, or interpolate them. The library does not inspect what the hook produces, including any `value` or `error_msg` you return, or exception text the hook raises.
- **Traceback frame locals.** When a load-time error is raised, library internals hold the raw env value in local variables (e.g. `raw_value` in `_process_field`); validator-hook errors additionally hold the coerced value in `_run_field_validator`/`_run_sensitive_validator` frame locals. The merged dotfile layer is in the same boat: `DotenvLayer.__repr__` is masked (key names and counts only), but a layer reference in frame locals (`dotenv_layer` in `_load_fields`) hands the `values` dict itself — every merged value in cleartext, including process-env values pulled in via `${VAR}` interpolation — to locals-capturing tools. Error-reporting tools that capture locals will record these — Sentry with `include_locals=True`, `pytest --showlocals`, or rich tracebacks. Do not enable local capture for processes that load configs containing secrets.
- **`FieldInfo` metadata other than a literal default.** `FieldInfo.__repr__` masks a `sensitive=True` field's literal default, and `SecretStr`/DSN default instances mask themselves, but `choices`, `description`, `regex`, and `alias` are printed verbatim. A plain-string default for a `SecretStr`/DSN field is also visible unless the field sets `sensitive=True`. Do not put secrets in field metadata.
