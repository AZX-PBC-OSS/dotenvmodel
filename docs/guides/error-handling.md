# Error Handling

dotenvmodel provides a structured exception hierarchy with clear, actionable error messages. This guide covers each exception type, catching patterns, and how to display all errors at once.

## Exception Hierarchy

All dotenvmodel exceptions inherit from `DotEnvModelError`:

```text
DotEnvModelError (base)
├── ValidationError
│   ├── MissingFieldError
│   ├── TypeCoercionError
│   ├── ConstraintViolationError
│   └── UnknownFieldError
├── MultipleValidationErrors
└── TypeAliasResolutionError (also inherits TypeError)
```

- **`DotEnvModelError`** — Base exception for all dotenvmodel errors
- **`ValidationError`** — Base class for all validation failures (missing fields, coercion, constraints, and unknown keys)
- **`MissingFieldError`** — A required field is not set
- **`TypeCoercionError`** — A value cannot be converted to the target type
- **`ConstraintViolationError`** — A value fails a validation constraint
- **`UnknownFieldError`** — `extra_policy="forbid"` found an env var neither a field nor `extra_ignored_vars` / `extra_ignored_prefixes` recognises
- **`MultipleValidationErrors`** — Multiple fields failed validation simultaneously
- **`TypeAliasResolutionError`**: A type alias in a field annotation cannot be expanded, for example a cyclic alias. It inherits from both `DotEnvModelError` and `TypeError`. `describe()`, `describe_configs()`, `describe_fields()`, `generate_env_example()`, `iter_fields()`, `load_field()`, and `load_field_with_source()` propagate it directly, while `load()`, `load_from_dict()`, and `reload()` wrap it in a field-scoped `TypeCoercionError`

## MissingFieldError

Raised when a required field has no value in any source (environment variables, `.env` files, or dict).

```python
from dotenvmodel import DotEnvConfig, Field, MissingFieldError


class AppConfig(DotEnvConfig):
    api_key: str = Field()


try:
    config = AppConfig.load()
except MissingFieldError as e:
    print(e)
```

!!! example "Error Output"

    ```text
    MissingFieldError: Required field 'api_key' is not set.

    Environment variable name: API_KEY
    Field type: str
    Hint: Set API_KEY in your environment or .env file
    ```

### Useful Attributes

| Attribute | Description |
|-----------|-------------|
| `field_name` | Name of the missing field |
| `env_var_name` | The environment variable name that should be set |
| `field_type` | The expected type (or `None`) |

## TypeCoercionError

Raised when a string value from the environment cannot be converted to the field's target type.

```python
from dotenvmodel import DotEnvConfig, Field, TypeCoercionError


class AppConfig(DotEnvConfig):
    port: int = Field(default=8000)


try:
    config = AppConfig.load_from_dict({"PORT": "abc"})
except TypeCoercionError as e:
    print(e)
```

!!! example "Error Output"

    ```text
    TypeCoercionError: Failed to coerce field 'port' to type int.

    Value: 'abc'
    Environment variable: PORT
    Error: invalid literal for int() with base 10: 'abc'
    Hint: Ensure PORT contains a valid int
    ```

### Useful Attributes

| Attribute | Description |
|-----------|-------------|
| `field_name` | Name of the field that failed coercion |
| `value` | The string value that couldn't be coerced |
| `error_msg` | Description of why coercion failed |
| `field_type` | The target type |
| `env_var_name` | The environment variable name |

For a `Json[...]` field, a parse failure or a root-container mismatch reports the parser's line/column detail or the expected container in `error_msg`, while `value` stays `None` and the raw JSON payload (which often holds service-account credentials or webhook secrets) is never attached to the error or its `__cause__`/`__context__` chain. On a sensitive `Json[...]` field (`Field(sensitive=True)`), `value` is the shared mask (`**********`) and `error_msg` is the generic redaction message instead, and the raw payload is still never attached.

## ConstraintViolationError

Raised when a value passes type coercion but fails a validation constraint (e.g., port out of range, string too short).

```python
from dotenvmodel import DotEnvConfig, Field, ConstraintViolationError


class AppConfig(DotEnvConfig):
    port: int = Field(default=8000, ge=1, le=65535)


try:
    config = AppConfig.load_from_dict({"PORT": "99999"})
except ConstraintViolationError as e:
    print(e)
```

!!! example "Error Output"

    ```text
    ConstraintViolationError: Field 'port' violates constraint.

    Value: 99999
    Constraint: le=65535
    Error: Value must be less than or equal to 65535
    Hint: Set PORT to a value that satisfies the constraint
    ```

### Useful Attributes

| Attribute | Description |
|-----------|-------------|
| `field_name` | Name of the field that violated a constraint |
| `value` | The value that violated the constraint |
| `constraint` | The constraint that was violated (e.g., `"le=65535"`) |
| `error_msg` | Human-readable constraint error |
| `env_var_name` | The environment variable name |
| `safe_message` | Whether `error_msg` may be surfaced on a sensitive-field failure (default `False`) |

### Masked values

For `SecretStr` and plain `Field(sensitive=True)` fields (including leaves inside a `Field(sensitive=True)` nested section), the `value` attribute and message show the mask (`**********`) instead of the plaintext. A sensitive plain-field coercion failure carries no chained cause or context. DSN-formatted errors instead keep their existing URL-password redaction (`user:***@host`) on constraint errors and mask `value` as `SecretStr('**********')` while retaining the scheme/host diagnostic on coercion errors. That diagnostic is the built-in credential-free `ValueError` message for `HttpUrl`, `PostgresDsn`, `RedisDsn`, and for a `BaseDsn` subclass that inherits a single built-in family's construction, parsing, and validation hooks unchanged (under the plain `type` metaclass) and sets its declarative class knobs with valid plain shapes: an exact `tuple` of canonical lowercase RFC 3986 scheme names (`[a-z][a-z0-9+.-]*`) for `allowed_schemes`, a real `bool` for `require_host`, `int | None` for `default_port`, and (for `PostgresDsn`) a real `bool` for `allow_driver`. Any subclass that overrides a construction, parsing, or validation hook, uses a custom metaclass, combines built-in families, or sets a knob outside those plain shapes reports the generic `Invalid <Type> value` instead, so custom exception prose never reaches the error. Every `TypeError` failure also uses the generic diagnostic, including a post-definition non-`bool` `allow_driver` mutation (setting a non-`bool` `allow_driver` in a `PostgresDsn` class body raises `TypeError` immediately at class definition). Because DSN redaction only covers userinfo, invalid-port-position, query-string, and fragment credentials (not URL path tokens), treat `value` on a DSN constraint error as secret if credentials appear in the path.

### Curated diagnostics for sensitive validators

A validator on a sensitive field is masked by default: any exception becomes a generic `validator=<name> rejected the value` with the mask as `value` and an empty exception chain. When the hook can produce a secret-free, actionable message, it can opt in by raising an exact `ValidationError` or `ConstraintViolationError` with `safe_message=True` and `value=None`:

```python
from dotenvmodel import ConstraintViolationError, DotEnvConfig, Field, SecretStr, ValidatorContext


def check_api_key(value: SecretStr, ctx: ValidatorContext) -> SecretStr:
    if not value.get_secret_value().startswith("sk-"):
        raise ConstraintViolationError(
            field_name=ctx.field_name,
            value=None,
            constraint="api-key-prefix",
            error_msg="API key must start with 'sk-'",
            safe_message=True,
        )
    return value


class AppConfig(DotEnvConfig):
    api_key: SecretStr = Field(validator=check_api_key)
```

The curated `error_msg` is surfaced on a freshly constructed `ConstraintViolationError`: `field_name` and `env_var_name` come from the loading field, `constraint` is `validator=<name>`, `value` is the mask, and both `__cause__` and `__context__` are empty. Nothing else from the hook exception is copied. Every other failure stays generically masked — an unmarked error, `safe_message=True` with a non-`None` `value`, a blank message, a `ValidationError`/`ConstraintViolationError` subclass, or a `ValueError`/`TypeError`/`RuntimeError`. The flag must be a real `bool`; passing a truthy non-bool raises `TypeError` when the error is constructed.

## UnknownFieldError

Raised when a class with `extra_policy = "forbid"` finds an environment variable the load's `extra_policy_scope` checks that no field in the config tree reads and no `extra_ignored_vars` entry or `extra_ignored_prefixes` prefix exempts. The key and any suggested spellings are reported by name only, and the value never enters the message or the exception, so a secret sitting in an unknown variable stays out of logs and error reports. When the key resembles a declared env-var name, the message also names the closest spellings and the exception lists them in `suggestions`.

```python
from dotenvmodel import DotEnvConfig, Field, UnknownFieldError


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"
    port: int = Field(default=8000)


# APP_PROT is set in the environment or in the config's dotfiles.
try:
    AppConfig.load()
except UnknownFieldError as e:
    print(e)
```

!!! example "Error Output"

    ```text
    UnknownFieldError: Unknown environment variable 'APP_PROT'.

    Environment variable: APP_PROT
    Did you mean: APP_PORT?
    Hint: Remove it, add a matching field, list it in extra_ignored_vars or extra_ignored_prefixes, or set extra_policy='ignore' to allow variables that no field reads
    ```

The `Did you mean:` line is omitted when the key has no close declared name, so the rest of the message is the same either way. The `extra_policy = "warn"` warning reports the same matches inline as `APP_PROT (did you mean: APP_PORT?)`; both surfaces draw from one shared matching engine, so a pre-flight check with [`find_unknown_env_vars()`](../api-reference/diagnostics.md) and a later load of the same schema agree on the suggestions.

One error is raised per unknown key; several aggregate into `MultipleValidationErrors` together with any field errors.

If the variable is one the application genuinely owns but does not model as a field — an orchestration flag or a `${VAR}` interpolation helper inside the prefix — list its exact name in the class-level `extra_ignored_vars` instead of disabling the policy:

```python
class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"
    extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})

    port: int = Field(default=8000)
```

When an entire namespace belongs to something else — an SDK's `APP_OTEL_*` or a feature-flag service's `APP_FEATURE_*` — exempt the prefix instead of enumerating every variable:

```python
class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"
    extra_ignored_prefixes = frozenset({"APP_OTEL_", "APP_FEATURE_"})

    port: int = Field(default=8000)
```

Both allowlists match literally and case-sensitively, so genuine typos still raise. A prefix exemption narrows the scan only: it never supplies the prefix scope a strict policy requires. See [Exempting Known Variables](prefixes.md#exempting-known-variables) and [Exempting a Whole Namespace](prefixes.md#exempting-a-whole-namespace) for the matching, inheritance, nested-section, and validation rules.

If the stray variables come from the ambient process environment rather than the application's own `.env` files, narrow the scan instead of listing them: `extra_policy_scope = "dotenv"` checks only the dotfiles (and a `load_from_dict()` dict's keys), so an unprefixed config can keep `read_environ=True` for values while enforcing `forbid` on the variables it owns. See [Checking Only the Config's Own Dotfiles](prefixes.md#checking-only-the-configs-own-dotfiles).

In an application composed of several config classes with overlapping prefix scopes, loading one class with `forbid` can report a sibling's variables as unknown. Run [`find_unknown_env_vars()`](../api-reference/diagnostics.md) across the whole set first and report the names it returns — it uses the same rules, returns `UnknownEnvVar` reports instead of raising, and attributes each name to the source it came from. Prefer it over catching `UnknownFieldError` for a multi-config pre-flight check.

### Useful Attributes

| Attribute | Description |
|-----------|-------------|
| `field_name` | The unknown key (no field exists to name instead) |
| `env_var_name` | The unknown key |
| `suggestions` | Close matches among the config tree's declared env-var names, nearest first; empty when the key resembles no declared name |
| `value` | Always `None` — values are never reported |
| `error_msg` | Short description of the problem |

## MultipleValidationErrors

When loading produces multiple validation failures, all errors are collected and raised together rather than failing on the first error. This provides a better developer experience by showing all problems at once.

```python
from dotenvmodel import DotEnvConfig, Field, MultipleValidationErrors


class AppConfig(DotEnvConfig):
    api_key: str = Field(min_length=32)
    port: int = Field(default=8000, ge=1, le=65535)
    workers: int = Field(default=4, ge=1, le=16)


try:
    config = AppConfig.load_from_dict(
        {
            "API_KEY": "too-short",
            "PORT": "99999",
            "WORKERS": "0",
        }
    )
except MultipleValidationErrors as e:
    for error in e.errors:
        print(f"  - {error.field_name}: {error.error_msg}")
```

!!! example "Error Output"

    ```text
    MultipleValidationErrors: Configuration validation failed with 3 error(s):

    1. ConstraintViolationError: String must be at least 32 characters long
       Field: api_key
       Value: 'too-short'
       Environment variable: API_KEY
       Constraint: min_length=32

    2. ConstraintViolationError: Value must be less than or equal to 65535
       Field: port
       Value: 99999
       Environment variable: PORT
       Constraint: le=65535

    3. ConstraintViolationError: Value must be greater than or equal to 1
       Field: workers
       Value: 0
       Environment variable: WORKERS
       Constraint: ge=1
    ```

### Useful Attributes

| Attribute | Description |
|-----------|-------------|
| `errors` | List of `ValidationError` instances (one per failed field) |

## Catching Patterns

The examples in this section use the following config class:

```python
from dotenvmodel import DotEnvConfig, Field


class AppConfig(DotEnvConfig):
    api_key: str = Field()
    database_url: str = Field()
```

### Catch Specific Exceptions

Catch individual exception types when you want different handling for different error kinds:

```python
import sys

from dotenvmodel import (
    ConstraintViolationError,
    MissingFieldError,
    MultipleValidationErrors,
    TypeCoercionError,
)

try:
    config = AppConfig.load()
except MissingFieldError as e:
    print(f"Missing: {e.env_var_name}")
    print(f"Hint: {e}")
    sys.exit(1)
except TypeCoercionError as e:
    print(f"Invalid type for {e.env_var_name}: {e.error_msg}")
    sys.exit(1)
except ConstraintViolationError as e:
    print(f"Constraint failed for {e.field_name}: {e.constraint}")
    sys.exit(1)
except MultipleValidationErrors as e:
    for error in e.errors:
        print(f"{error.field_name}: {error.error_msg}")
    sys.exit(1)
```

### Catch All Validation Errors

Catch `ValidationError` for a single validation failure (missing fields, coercion, constraints, and unknown keys). When several fields fail at once the errors aggregate into `MultipleValidationErrors`, which is not a `ValidationError`, so catch both:

```python
import sys

from dotenvmodel import MultipleValidationErrors, ValidationError

try:
    config = AppConfig.load()
except (ValidationError, MultipleValidationErrors) as e:
    errors = e.errors if isinstance(e, MultipleValidationErrors) else [e]
    for error in errors:
        print(f"Config error in {error.field_name}: {error.error_msg}")
    sys.exit(1)
```

### Catch All dotenvmodel Errors

Catch `DotEnvModelError` to handle any dotenvmodel error, including `MultipleValidationErrors`:

```python
import sys

from dotenvmodel import DotEnvModelError

try:
    config = AppConfig.load()
except DotEnvModelError as e:
    print(f"Configuration error: {e}")
    sys.exit(1)
```

Note that `ValueError` is not a `DotEnvModelError`. An invalid resolved environment name (path-traversal protection), and a strict `extra_policy` on a load that reads the process environment into its scan (`extra_policy_scope = "all"`) without usable prefix scope — no `env_prefix` anywhere in the config tree, or an empty-prefix root container with leaves that would read unprefixed variables — raise plain built-in `ValueError`s, so `except DotEnvModelError` does not catch them. Those load-time messages also suggest `extra_policy_scope='dotenv'` as the way to keep `read_environ=True` and check only the dotfiles; `find_unknown_env_vars()` never offers that hint, because its sources are its own arguments.

!!! tip "Catching order"

    When using multiple `except` blocks, order matters. Always catch specific exceptions before general ones:

    ```python
    except MissingFieldError:      # Most specific
    except TypeCoercionError:      # Specific
    except ConstraintViolationError:  # Specific
    except MultipleValidationErrors:  # Aggregated field errors (not a ValidationError)
    except ValidationError:        # General validation
    except DotEnvModelError:       # Most general (catches MultipleValidationErrors too)
    ```

### Handling MultipleValidationErrors

When you want to show all errors at once, catch `MultipleValidationErrors`:

```python
import sys

from dotenvmodel import MultipleValidationErrors

try:
    config = AppConfig.load()
except MultipleValidationErrors as e:
    print(f"Configuration failed with {len(e.errors)} error(s):\n")
    for error in e.errors:
        print(f"  - {error.field_name} ({error.env_var_name}): {error.error_msg}")
    sys.exit(1)
```

!!! note "MultipleValidationErrors vs individual errors"

    dotenvmodel collects all validation errors and raises `MultipleValidationErrors` when more than one error is collected. If only one error is collected, the specific exception (`MissingFieldError`, `TypeCoercionError`, `ConstraintViolationError`, or `UnknownFieldError`) is raised directly.

## See Also

- [Exceptions API Reference](../api-reference/exceptions.md) — Full exception class hierarchy and attributes
- [Diagnostics API Reference](../api-reference/diagnostics.md) — `find_unknown_env_vars()` reports the same unknown keys without raising, across several config classes
- [Validation](validation.md) — Defining constraints that trigger `ConstraintViolationError`
- [Field Definitions](fields.md) — `Field()` parameters for required fields and constraints
