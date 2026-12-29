# Validation

dotenvmodel validates field values at load time, catching configuration errors before your application starts. All validation happens once during `load()` — there is zero runtime overhead when accessing fields afterwards.

Constraints are defined as parameters to `Field()`. This page covers every supported constraint with valid and invalid examples.

For the complete API reference, see [Validation API](../api-reference/validation.md).

!!! note "Empty vs missing values"
    `Optional[T]` fields that are not explicitly required map missing **and** empty values to `None` and skip constraints (whereas an explicitly required `Optional[T]` declared with `Field(...)`, `Required`, or bare `...` raises `MissingFieldError` on an empty value — or on whitespace normalized to empty for a non-string scalar), while plain `str` preserves empty strings as real values. For every other non-`Optional` field an empty value counts as unset at field resolution time: a required scalar (including `bool`) raises `MissingFieldError`, a defaulted scalar resolves its default (which is then validated), and collections — including `Json[list]`/`Json[dict]`, variadic `tuple[T, ...]`, and `tuple[()]` — become their empty collection, except fixed-length tuples (`tuple[T1, T2, ...]`), which enforce their exact element count and raise `TypeCoercionError` on `""`. A **whitespace-only** value (`"   "`, `"\t\n"`) takes the same unset path for non-`Optional` non-string scalars (`bool`, `int`, `float`, `Decimal`, `UUID`, `datetime`, `date`, `timedelta`, `Path`, bare `Json`, and scalar `Json[T]`) and resolves a non-required `Optional` one to `None` (or raises `MissingFieldError` when explicitly required), independently of `strip_strings`; string-like fields (`str`, `SecretStr`, DSNs) retain their configured stripping, a `date` field also strips when configured, collections retain their item/pair parsing, and `Json[list]`/`Json[dict]` retain their existing coercion without this whitespace-only unset normalization. (`Literal` and `Enum`/`IntEnum` fields follow the member-matching rules from [Literal Types](types.md#literal-types) and [Enum Types](types.md#enum-types): a defaulted, non-`Optional` one treats a blank value as unset and resolves its default — which is then validated — a required non-`Optional` one raises `TypeCoercionError`, an `Optional` one maps `""` to `None` when not explicitly required (raising `MissingFieldError` on `""` when explicitly required) and raises `TypeCoercionError` on unmatched whitespace, and a declared blank or whitespace-only member still matches first — an exact member is taken verbatim, so `strip`/`strip_strings` never rewrites it.) Across configuration layers, precedence is still presence-based: an empty or whitespace-only value in the winning layer suppresses lower layers rather than falling through to them. So "validate only if present" is spelled `str | None = Field(default=None, min_length=...)`.

---

## Numeric and Temporal Constraints

The bound constraints (`ge`, `le`, `gt`, `lt`) apply to `int`, `float`, `Decimal`, `timedelta`, `datetime`, and `date` fields. A bound's value family must match the field's declared type: numeric bounds (`int`, `float`, `Decimal`) for a numeric field, a `timedelta` bound for a `timedelta` field, a `datetime` bound for a `datetime` field, and a `date` bound for a `date` field. `bool` is rejected as a bound. `multiple_of` is numeric-only and is covered in [Multiple-Of Steps](#multiple-of-steps).

| Parameter | Operator | Description |
|-----------|----------|-------------|
| `ge` | `>=` | Value must be greater than or equal |
| `le` | `<=` | Value must be less than or equal |
| `gt` | `>` | Value must be greater than |
| `lt` | `<` | Value must be less than |
| `multiple_of` | exact `%` | Value must be an exact integer multiple of the step (numeric fields only) |

### Examples

```python
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from dotenvmodel import DotEnvConfig, Field


class Config(DotEnvConfig):
    # Greater than or equal (>=)
    min_connections: int = Field(ge=1)

    # Less than or equal (<=)
    max_connections: int = Field(le=100)

    # Greater than (>)
    timeout: float = Field(gt=0)

    # Less than (<)
    percentage: float = Field(lt=100.0)

    # Combined constraints
    port: int = Field(default=8000, ge=1, le=65535)
    pool_size: int = Field(default=10, ge=1, le=100)

    # Works with Decimal too
    tax_rate: Decimal = Field(ge=Decimal("0"), le=Decimal("1"))

    # Temporal bounds: durations and calendar values
    cache_ttl: timedelta = Field(ge=timedelta(minutes=5), le=timedelta(days=1))
    released_on: date = Field(ge=date(2025, 1, 1))
    starts_at: datetime = Field(gt=datetime(2025, 1, 1, tzinfo=UTC))
```

!!! example "Valid vs Invalid"
    === "Valid"

        ```bash
        # .env
        MIN_CONNECTIONS=5
        MAX_CONNECTIONS=50
        TIMEOUT=30.0
        PERCENTAGE=75.5
        PORT=8000
        TAX_RATE=0.08
        CACHE_TTL=PT30M
        RELEASED_ON=2025-01-15
        STARTS_AT=2025-06-01T00:00:00Z
        ```

        ```python
        config = Config.load()  # All validations pass
        ```

    === "Invalid"

        ```bash
        # .env
        MIN_CONNECTIONS=0    # violates ge=1
        MAX_CONNECTIONS=150  # violates le=100
        TIMEOUT=0            # violates gt=0
        PERCENTAGE=100.0     # violates lt=100.0
        PORT=99999           # violates le=65535
        TAX_RATE=0.08
        CACHE_TTL=30s        # violates ge=PT5M
        RELEASED_ON=2024-12-31  # violates ge=2025-01-01
        STARTS_AT=2025-06-01T00:00:00Z
        ```

        ```python
        # Raises MultipleValidationErrors (7 fields fail). The port entry reads:
        # Field 'port' violates constraint.
        # Value: 99999
        # Constraint: le=65535
        # Error: Value must be less than or equal to 65535
        ```

        Temporal bounds render in the error in the same ISO form the environment
        carries: `Constraint: ge=PT5M` for a duration and `Constraint: ge=2025-01-01`
        for a date.

!!! warning "Contradictory constraints"
    `Field()` raises `ValueError` at class definition time if you specify impossible constraints: `ge > le`, `gt >= lt`, `ge >= lt`, and `gt >= le`. This fails fast so you catch the bug immediately, not at runtime.

!!! warning "NaN bounds are rejected"
    Nothing ever compares true against `NaN`, so a `NaN` bound would silently disable its own constraint. `Field()` raises `ValueError` at class definition time when `ge`, `le`, `gt`, or `lt` is `NaN` (e.g. `float("nan")` or `Decimal("NaN")`). Infinite bounds such as `le=float("inf")` remain valid.

!!! warning "Bounds must share one value family"
    Every bound on a field must constrain the same value family, because one field holds one value. `Field(ge=date(...), le=datetime(...))` and `Field(ge=1, le=timedelta(...))` raise `ValueError` at `Field()` construction. `datetime` bounds must also be all timezone-aware or all naive: comparing a naive datetime with an aware one raises `TypeError`, so `Field(ge=datetime(2025, 1, 1), le=datetime(2025, 2, 1, tzinfo=UTC))` is rejected.

    The bound family must also match the field's resolved type. A `timedelta` bound on an `int` field or a `date` bound on a `datetime` field raises `TypeError` when the class is defined, before anything is loaded. `Optional[T]` and PEP 695 aliases are resolved first, so `timedelta | None` and an alias of `date` are checked exactly like their expanded spellings. Numeric bounds on bare `Json` or non-numeric `Json[...]` annotations are rejected at class definition as well, rather than applying conditionally only when a decoded payload happens to be numeric.

!!! note "Bounded numeric values must be finite"
    A numeric field carrying any of `ge`, `le`, `gt`, or `lt` must load a finite value: `nan`, `inf`, and `-inf` raise `ConstraintViolationError` with `Constraint: finite` rather than silently satisfying every bound. This holds regardless of the `allow_non_finite` policy, and `Field(finite=False)` cannot be combined with a bound.

!!! note "Datetime values and bounds must agree on timezone awareness"
    A naive `datetime` value cannot be ordered against a timezone-aware bound (or the reverse) — the comparison itself raises `TypeError`. dotenvmodel reports that as a `ConstraintViolationError` naming both sides instead of leaking the `TypeError`. Declare the bound with the same awareness your values load with.

### Multiple-Of Steps

`multiple_of` requires a value to be an exact integer multiple of a positive step. It applies to `int`, `float`, `Decimal`, their `Optional` forms, and disjoint `Literal | Scalar` unions whose scalar arm is one of them (`int | Literal["auto"]`). Declaring it on any other annotation — `bool`, temporal scalars, collections, `Json[...]`, nested sections, standalone `Literal`, `Enum`/`IntEnum`, or a custom numeric subclass — raises `TypeError` at class definition.

```python
from decimal import Decimal
from typing import Literal

from dotenvmodel import DotEnvConfig, Field


class Config(DotEnvConfig):
    # Integer step
    chunk_size: int = Field(default=1024, multiple_of=256)

    # Currency cents: 1.25 is a multiple of 0.01
    price: Decimal = Field(default=Decimal("1.25"), multiple_of=Decimal("0.01"))

    # A float step is the decimal it spells, so 0.3 is a multiple of 0.1
    ratio: float = Field(default=0.3, multiple_of=0.1)

    # A declared union sentinel is never divided
    workers: int | Literal["auto"] = Field(default="auto", multiple_of=2)
```

The comparison is exact, with no floating-point division and no rounding through the ambient `decimal` context:

- An `int` value with an `int` step uses exact integer modulo.
- A finite `float` is read through its shortest decimal spelling, so `0.3` is a multiple of `0.1` while `0.30000000000000004` is not. `Decimal(str(x))` is the conversion, never the binary approximation.
- A `Decimal` value is judged on its exact digits and exponent, so `1e10000000` costs no allocation of `10**10000000`, and a low-precision or trap-enabled `decimal.localcontext()` cannot change the answer.
- `0` is a multiple of every positive step; the sign of a value does not affect divisibility, so `-300` is a multiple of `100` while `-250` is not.

Zero, negative, `NaN`, and infinite steps are rejected at `Field()` construction with `ValueError`/`TypeError`, and `finite=False` cannot be combined with `multiple_of`: a value constrained to a step must be finite. At load time a non-finite value raises `ConstraintViolationError` with `Constraint: finite`, and a wrong-typed value (including `bool`, which Python classes as an `int`) fails closed with `Constraint: multiple_of=<step>`. `None` on an `Optional` field and `validate=False` skip the check, and a declared union sentinel bypasses it because a sentinel is a constant, not a quantity.

```python
# Raises ConstraintViolationError:
# Field 'chunk_size' violates constraint.
# Constraint: multiple_of=256
# Error: Value must be a multiple of 256
```

`describe()` and generated `.env.example` files render the step beside the other numeric constraints, for example `# Type: int | Constraints: ge=1, multiple_of=256`.

### Non-Finite Numbers

By default an unbounded `float` or `Decimal` field accepts `NaN`, `+inf`, and `-inf` (the 1.x behaviour). To require finite numeric settings, set `allow_non_finite = False` on the config class:

```python
from decimal import Decimal

from dotenvmodel import DotEnvConfig, Field


class Config(DotEnvConfig):
    allow_non_finite = False

    sampling_ratio: float = Field(default=1.0)  # NaN and ±inf rejected
    budget: Decimal = Field(default=Decimal("0"))  # NaN, sNaN, and ±inf rejected
    retries: int = Field(default=3)  # unaffected: int cannot be non-finite
```

A rejected value raises `ConstraintViolationError` with `Constraint: finite`, whether it comes from the environment, `load_from_dict()`, or a resolved default. `None` on an `Optional[float]`/`Optional[Decimal]` field still passes.

`Field(finite=...)` is the per-field override and is tri-state:

```python
class Config(DotEnvConfig):
    allow_non_finite = False

    ratio: float = Field(default=1.0)  # inherits the strict class policy
    raw_metric: float = Field(default=1.0, finite=False)  # unbounded opt-out
    sentinel: float = Field(default=1.0, finite=True)  # works under any policy
```

A nested config section inherits the enclosing section's `allow_non_finite` unless the nested class — or a base or mixin between it and `DotEnvConfig` — declares its own, exactly like `strip_strings`, `url_unquote_secrets`, and `interpolate_values`. A per-field `finite` still wins over both.

Declarations are checked as early as their inputs allow: `Field()` validates its own arguments immediately, resolvable annotations are checked when the class is defined, and an alias that resolves only later is checked at load:

- `finite=False` together with any `ge`/`le`/`gt`/`lt` bound raises `ValueError`; a bounded numeric field always requires a finite value.
- Explicit per-field `Field(finite=True)` or `Field(finite=False)` is limited to `float` and `Decimal` annotations — and their `Optional` forms, unions whose every non-`None` arm is one of them, and [disjoint literal unions](types.md#disjoint-literal-unions) whose scalar arm is one of them (`float | Literal["off"]`) — declaring it on `int`, `str`, collections, `Json[T]`, temporal scalars, or nested sections raises `TypeError`.
- A non-bool `allow_non_finite` or `finite` raises `TypeError`.

Class-level `allow_non_finite = False` enforces finiteness on any decoded `float` or `Decimal` **root** value — including a non-finite scalar root decoded by bare `Json` or scalar `Json[T]` (for example, `Json[float]` receiving `NaN`). It does **not** recursively walk nested JSON containers (`[NaN]` or `{"a": NaN}` remain accepted as decoded JSON arrays/objects).

`describe()` renders `finite` in the constraints column whenever the effective policy requires finiteness for a direct `float`/`Decimal` field or a scalar/bare `Json` field, and `iter_fields()` exposes the effective policy value as `spec.field_info.finite`.

---

## String Constraints

String constraints apply to `str` and `SecretStr` fields.

| Parameter | Description |
|-----------|-------------|
| `reject_blank` | Reject a value that is empty or contains only Unicode whitespace. See [Blank Rejection](#blank-rejection) |
| `min_length` | Minimum string length (inclusive) |
| `max_length` | Maximum string length (inclusive) |
| `regex` | Regular expression pattern the string must match (uses `re.match`) |
| `starts_with` | Required string prefix |
| `ends_with` | Required string suffix |

### Examples

```python
from dotenvmodel import DotEnvConfig, Field
from dotenvmodel.types import SecretStr


class Config(DotEnvConfig):
    # Minimum length
    api_key: str = Field(min_length=32)

    # Maximum length
    username: str = Field(max_length=20)

    # Regex pattern
    email: str = Field(regex=r"^[\w\.-]+@[\w\.-]+\.\w+$")

    # Required prefix / suffix
    client_key: str = Field(starts_with="sk-")
    signed_token: str = Field(ends_with=".sig")

    # Combined constraints
    password: str = Field(min_length=8, max_length=128, regex=r"^(?=.*[A-Z])(?=.*[a-z])(?=.*\d).+$")

    # SecretStr supports the same constraints
    secret: SecretStr = Field(min_length=32)
```

!!! example "Valid vs Invalid"
    === "Valid"

        ```bash
        # .env
        API_KEY=this-is-a-very-long-api-key-with-32+chars
        USERNAME=johndoe
        EMAIL=john.doe@example.com
        CLIENT_KEY=sk-live-abc123
        SIGNED_TOKEN=payload.sig
        PASSWORD=SecurePass123
        SECRET=this-is-a-very-long-secret-value-32chars
        ```

        ```python
        config = Config.load()  # All validations pass
        ```

    === "Invalid"

        ```bash
        # .env
        API_KEY=short                       # violates min_length=32
        USERNAME=a_very_long_username_value # violates max_length=20
        EMAIL=not-an-email                  # violates regex pattern
        CLIENT_KEY=sk-live-abc123
        SIGNED_TOKEN=payload.sig
        PASSWORD=weak                       # violates min_length=8 and regex
        SECRET=this-is-a-very-long-secret-value-32chars
        ```

        ```python
        # Raises MultipleValidationErrors (api_key, username, email, and password fail).
        # The api_key entry reads:
        # Field 'api_key' violates constraint.
        # Value: 'short'
        # Constraint: min_length=32
        # Error: String must be at least 32 characters long
        ```

!!! note "Regex uses `re.match`"
    The `regex` constraint uses `re.match`, which anchors at the **start** of the string. Include `^` and `$` in your pattern to anchor both ends, as shown in the examples above.

!!! warning "Use linear-time patterns (ReDoS)"
    `regex` and `strip` with an `re.Pattern` run developer-supplied patterns against env values, which can be operator-controlled. Avoid patterns with nested quantifiers (e.g. `(a+)+`, `(a*)*`) that can cause catastrophic backtracking (ReDoS). Prefer anchored, linear-time patterns.

### Blank Rejection

`reject_blank=True` rejects a resolved value that is empty or contains only Unicode whitespace (`" "`, `"\t\n"`, a non-breaking space). It runs **before** `min_length`, so a blank value reports `reject_blank=True` rather than a length violation that would suggest adding characters:

```python
from dotenvmodel import DotEnvConfig, Field
from dotenvmodel.types import SecretStr


class Config(DotEnvConfig):
    # A 16-character whitespace value passes min_length=16 but is still rejected
    session_secret: SecretStr = Field(min_length=16, strip=False, reject_blank=True)
```

```bash
# .env
SESSION_SECRET="                "
```

```python
# Raises ConstraintViolationError:
# Field 'session_secret' violates constraint.
# Constraint: reject_blank=True
# Error: String must not be empty or whitespace-only
```

The constraint decides the value that the ordinary pipeline has already resolved, and every earlier step still runs first:

- **Whitespace counts as content:** with `strip=False` a valid value keeps its leading and trailing spaces (`"  valid-secret-value  "` loads unchanged), while a whitespace-only value is still blank and rejected. With stripping enabled, a whitespace-only value arrives as `""`; when that empty string remains a resolved value it is rejected, while the missing, `Optional`, and default-fallback rules below still apply.
- **Missing vs blank:** on a required `SecretStr` field an empty value is *missing* and raises `MissingFieldError`; whitespace-only values raise the blank rejection. On a plain `str` field an empty value is a real value and raises the blank rejection.
- **Optional fields:** a non-explicitly-required `Optional[str]` / `Optional[SecretStr]` maps an empty value to `None` before constraints run, so the blank rejection never fires for it; a whitespace-only value is still rejected unless stripping empties it first. Declaring the field explicitly required (`Field(...)`) sends an empty value to the missing-field path (`MissingFieldError`), while a whitespace-only value is a real value and raises the blank rejection — or, once stripped to empty, is missing again.
- **Defaulted fields:** a present blank value on a defaulted plain `str` is rejected. A defaulted `SecretStr` falls back to its default when the value is empty or is stripped to empty; with `strip=False` a whitespace-only value stays a real value and is rejected. A blank *default* (including a blank `default_factory` result) is rejected like any other resolved value.
- **URL-decoded secrets:** `SecretStr` values are URL-decoded (when `url_unquote` is enabled) before the check, so a value of `%20` sequences is rejected as blank too.
- **Validators and `validate=False`:** `before` hooks run before the check and can supply a non-blank value; `validate=False` skips it like every built-in constraint.

`reject_blank=True` is accepted only on exact `str` and `SecretStr` annotations (their `Optional` forms and [type aliases](types.md#type-aliases) included). Any other annotation — DSNs, `str` subclasses, enums, literals, collections, disjoint `Literal | Scalar` unions — is rejected with `TypeError` at class definition (a deferred alias that resolves to an unsupported type instead raises `TypeCoercionError` at load time), so a disjoint union never carries `reject_blank` alongside its other string constraints. In Pydantic models, validating a mapping through a `DotEnvConfig`-typed field runs the same pipeline and rejects blank values, while an already-loaded instance passes through unchanged.

!!! note "Checking blankness after loading"
    To treat an empty and a whitespace-only `SecretStr` the same after loading, use [`SecretStr.is_blank()`](types.md#truthiness-and-blank-secrets) — `reject_blank` rejects the value at load time instead.

---

## Choice Validation

The `choices` parameter restricts a field to a fixed set of allowed values. Validation happens **after** type coercion, so the coerced value must be in the list.

`choices` accepts any `Sequence` (a list, a tuple, or a custom sequence) and snapshots it into `FieldInfo.choices` as a `list`, copying nested built-in containers inside the entries. Mutating the sequence you passed after the field is declared therefore cannot change the allowed values or introduce a casefold collision for a `case_sensitive=False` field. Opaque choice entries, such as locks or custom objects, are shared references and must be treated as read-only; mutating a shared opaque object can still affect matching, rendering, or loading where it is read. A `str`, `bytes`, `bytearray`, or `memoryview` is rejected even though it is a `Sequence` (it would read as one member per character), as is any set, dict, generator, or scalar, with a `TypeError` naming the value's type and never echoing an entry.

```python
class Config(DotEnvConfig):
    environment: str = Field(
        default="dev",
        choices=["dev", "test", "staging", "prod"],
    )

    log_level: str = Field(
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    )
```

!!! example "Valid vs Invalid"
    === "Valid"

        ```bash
        # .env
        ENVIRONMENT=staging
        LOG_LEVEL=DEBUG
        ```

        ```python
        config = Config.load()
        assert config.environment == "staging"
        assert config.log_level == "DEBUG"
        ```

    === "Invalid"

        ```bash
        # .env
        ENVIRONMENT=production  # not in choices
        LOG_LEVEL=TRACE         # not in choices
        ```

        ```python
        # Raises MultipleValidationErrors (both fields fail):
        # 1. ConstraintViolationError: Value must be one of: ['dev', 'test', 'staging', 'prod']
        #    Field: environment
        #    Value: 'production'
        #    Constraint: choices=['dev', 'test', 'staging', 'prod']
        # 2. ConstraintViolationError: Value must be one of: ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']
        #    Field: log_level
        #    Value: 'TRACE'
        #    Constraint: choices=['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']
        ```

!!! tip "Choices work with any type"
    `choices` validates after type coercion, so you can use it with `int`, `bool`, or any type. For example: `port: int = Field(default=80, choices=[80, 443, 8080])`.

    On `SecretStr` fields, `choices` compares the secret's plaintext, so plain-string choices work; the allowed choices are listed in the error while the attempted value stays masked.

### Case-Insensitive Choices

`Field(case_sensitive=False)` matches a plain-string input against `choices` (and `Literal[...]` members) with `str.casefold()` and returns the declared spelling. It is rejected on `SecretStr`, DSN, and `Enum` fields, and on fields with no plain-string member to match.

```python
class Config(DotEnvConfig):
    log_level: str = Field(
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        case_sensitive=False,
    )


config = Config.load_from_dict({"LOG_LEVEL": "warning"})
config.log_level  # 'WARNING' — normalized to the declared choice
```

The normalization happens before validation, so `load_from_dict(..., validate=False)` returns the same canonical value for a matching input; an input that matches no choice is left as written, and `validate=True` still raises `ConstraintViolationError` (with the usual sensitive masking). A member list whose entries collide under `str.casefold()` (such as `choices=["Dev", "dev"]`) is rejected at declaration time, because the canonical spelling would be ambiguous. See [Case-Insensitive Matching](fields.md#case-insensitive-matching) for the full declaration rules.

---

## Path Checks

Three `Path` options check the filesystem: `require_exists`, `require_file`, and `require_dir`. `require_file` and `require_dir` imply `require_exists`, accept a symlink that points at the required kind, and cannot be combined.

```python
from pathlib import Path


class Config(DotEnvConfig):
    certificate: Path = Field(require_file=True)
    data_dir: Path = Field(require_dir=True)
```

```python
Config.load_from_dict({"CERTIFICATE": "/etc/ssl/cert.pem", "DATA_DIR": "/var/lib/app"})
Config.load_from_dict({"CERTIFICATE": "/var/lib/app", "DATA_DIR": "/var/lib/app"})
# TypeCoercionError: ... Path is not a file: /var/lib/app
```

| Option | Accepts | Rejects |
|--------|---------|---------|
| `require_exists` | any existing path, file or directory | a missing path, a broken symlink |
| `require_file` | a regular file, or a symlink to one | a directory, a missing path, a broken symlink, a FIFO or socket |
| `require_dir` | a directory, or a symlink to one | a file, a missing path, a broken symlink |

The checks run whenever a `Path` value is finalized, so they apply on every surface (`load()`, `load_from_dict()`, `reload()`, `with_overrides()`, `load_field()`) and even with `validate=False`. They apply per element when a collection holds `Path`, and to a typed `Path` default or `default_factory` result, not just to values read from the environment. Resolution still runs first when `resolve_path` is `True`, so the check sees the symlink's target and, for a `resolve_relative_to="env_dir"` field, the path anchored to the load's base directory.

A filesystem error that is not an absent path, such as `PermissionError`, propagates unchanged on a non-sensitive field. On a sensitive field the path is masked and the exception chain is detached, because the path itself may be the secret. Declaring `require_file`, `require_dir`, or `resolve_relative_to="env_dir"` on an unsupported annotation raises `TypeError` when the class is defined. See [Path Options](fields.md#path-options) for the declaration rules.

`describe()` and `generate_env_example()` name these options in the constraints column, so a required file, a required directory, or a path anchored to the load's `env_dir` is visible in generated documentation. They render only the options that change a load: `require_exists` is left out when `require_file` or `require_dir` already implies it, and a default `Path` setting adds nothing. See [Configuration Documentation](configuration-docs.md#shared-variables-across-configurations) for how two declarations of one variable reconcile their path requirements.

---

## Custom Validators

For logic the built-in constraints can't express, attach a `validator` hook. It receives the **coerced, built-in-constraint-validated** value plus a `ValidatorContext` (field name and resolved env var name), and its return value becomes the final field value — so a hook can also transform.

```python
from dotenvmodel import DotEnvConfig, Field, SecretStr, ValidatorContext


def check_api_key(value: SecretStr, ctx: ValidatorContext) -> SecretStr:
    # The hook receives the coerced value: a SecretStr stays wrapped,
    # so call get_secret_value() to inspect the plaintext.
    if not value.get_secret_value().startswith("sk-"):
        # ValueError/TypeError are wrapped in ConstraintViolationError and
        # aggregate into MultipleValidationErrors like any other failure
        raise ValueError(f"{ctx.env_var_name} must start with 'sk-'")
    return value


class Config(DotEnvConfig):
    api_key: SecretStr = Field(validator=check_api_key)

    # Transform example: normalize to lowercase
    region: str = Field(default="us-east-1", validator=lambda v, ctx: v.lower())
```

Semantics:

- The hook receives the **coerced** value. A `SecretStr` stays wrapped — use `get_secret_value()` to inspect the plaintext.
- Runs **after** built-in constraints, on non-`None` values only, and even with `validate=False` (transformation is part of loading, not validation).
- Built-in constraints are **not** re-run on a transformed value (pydantic "after"-mode semantics).
- A plain `str` result from a hook is re-wrapped in a declared `SecretStr`/DSN type so the secret stays masked in `repr`; a `sensitive=True` plain-type field — and a collection field — keeps its declared type, since the mask is applied only on display paths.
- Returning `None` on a non-`Optional` field raises `TypeCoercionError`.
- A `ValueError` or `TypeError` from the hook is wrapped in `ConstraintViolationError` with `constraint="validator=<fn name>"`.
- Raise `ConstraintViolationError` directly for a fully custom message on non-sensitive fields (passed through untouched).

!!! warning "Sensitive-field leak prevention"
    For sensitive fields (`SecretStr`, DSN types, collection types holding either, or `Field(sensitive=True)`, including leaves inside a `Field(sensitive=True)` nested section), **any** exception from the hook is masked by default to a generic `ConstraintViolationError` with no exception chaining — the hook's exception text is never embedded in the error or its `__cause__`/`__context__` chain, so a carelessly written hook cannot leak the secret or URL password into logs. For non-sensitive fields, `str(e)` is embedded in the error message and the original exception is chained.

    A hook that can produce a secret-free, actionable diagnostic can opt in by raising an exact `ValidationError` or `ConstraintViolationError` with `safe_message=True` and `value=None`:

    ```python
    from dotenvmodel import ConstraintViolationError, ValidatorContext


    def check_api_key(value, ctx: ValidatorContext):
        if not value.get_secret_value().startswith("sk-"):
            raise ConstraintViolationError(
                field_name=ctx.field_name,
                value=None,
                constraint="api-key-prefix",
                error_msg="API key must start with 'sk-'",
                safe_message=True,
            )
        return value
    ```

    Only `error_msg` carries over: the raised error is freshly constructed, so its `field_name`/`env_var_name` come from the loading field, its `constraint` is `validator=<name>`, its `value` is the shared mask, and its exception chain is empty. Every other failure — an unmarked error, `safe_message=True` with a non-`None` `value`, a blank message, a `ValidationError`/`ConstraintViolationError` **subclass**, or a `ValueError`/`TypeError`/`RuntimeError` — stays generically masked. `safe_message` must be a real `bool`; a truthy non-bool raises `TypeError` when the error is constructed.

---

## Decorator Validators: `field_validator`

Validation logic doesn't have to live inside the `Field(...)` expression. Decorate a method with `@field_validator("field_name")` and the metaclass attaches it to that field. The hook receives the same `(value, ctx)` contract as `Field(validator=...)`, its return value feeds the next pipeline stage, and you can attach **several** hooks to one field (stacking the decorator on one method also registers it for several fields).

```python
import logging

from dotenvmodel import DotEnvConfig, Field, ValidatorContext, field_validator


class AppConfig(DotEnvConfig):
    log_level: str = Field(default="ERROR", strip=True)

    # Normalize the raw string before coercion...
    @field_validator("log_level", mode="before")
    def uppercase_log_level(self, value: str, ctx: ValidatorContext) -> str:
        return value.upper()

    # ...then map the coerced value to a logging level
    @field_validator("log_level")
    def convert_to_logging_int(self, value: str, ctx: ValidatorContext) -> int:
        return logging.getLevelNamesMapping().get(value, logging.ERROR)
```

With `LOG_LEVEL= info` the before hook uppercases to ` INFO`, the built-in strip removes the whitespace, coercion yields `"INFO"`, and the after hook maps it to `20`.

### Modes

| Mode | Receives | Runs | May |
|------|----------|------|-----|
| `mode="after"` (default) | The coerced, built-in-constraint-validated value — identical semantics to `Field(validator=...)` | After coercion and built-in constraints; never on `None`; even with `validate=False` | Transform (built-ins are not re-run) |
| `mode="before"` | The raw external string (environment or `load_from_dict()` value) | Before the built-in `strip` and before type coercion; even with `validate=False` | Replace the raw value — a `str` result feeds strip and coercion; a declared-type result is used as-is |

A `before` hook may return a non-string: a value that is already an instance of the field's declared type (Optional-unwrapped — a `list` counts for `list[str]`, its elements pass through untouched), or a declared member of a `Literal` matched by exact type, is used as-is, skipping strip and coercion, so constraints and later hooks see it directly. A `str` return always re-enters the normal strip/coercion path. Any other non-string return (e.g. `5` for a `str` field, or `True` for `Literal[1]`) raises `TypeCoercionError` naming the returned and declared types.

!!! note "Before hooks never see defaults"
    `mode="before"` hooks run only on external values sourced from the environment, a `load_from_dict()` dict, or an exact-`str` override (`with_overrides()` or `load(..., overrides=...)`). Defaults are author-controlled values that already have their final form — normalizing external input never applies to them — so they skip before hooks. After hooks, like the inline `validator=`, still run on defaults.

!!! note "Overrides split on the value's runtime type"
    `with_overrides()`, `load(overrides=...)`, and `reload(overrides=...)` route each override the same way. An **exact `str`** value is external input: it takes the full pipeline above, including `mode="before"` hooks, strip, URL unquoting, coercion, and the blank-value default fallback. Any other value is already typed, so it skips `mode="before"` hooks and strip entirely and is adopted only if it already matches the declared type (`SecretStr`/DSN values stay wrapped, a `bool` never satisfies an `int`/`float`/`Decimal` field, `None` needs an `Optional` field, and parameterized collections are checked element by element). A `str` subclass — `StrEnum`, a DSN — counts as typed, not as an exact `str`.

    Both forms then run the built-in constraints (unless `validate=False`) and the inline/`after` hooks, so a `mode="before"` hook that normalizes raw text never fails on a value the caller already built.

### Supported callable forms

The receiver is detected from the first positional parameter's name:

- Plain method — `def hook(self, value, ctx)`: bound to the loading instance (during `reload()`, bound to a temporary staging clone whose attributes are cleared once `reload()` completes — do not retain or publish `self` or bound methods of `self` in external registries, caches, or callbacks; register the instance after `load()`/`reload()` returns instead)
- `@classmethod` — `def hook(cls, value, ctx)`: bound to the config class
- `@staticmethod` or module-level function — `def hook(value, ctx)`: no receiver. Decorate the module-level function at module level and assign it inside the class body.

Either decorator order works (`@field_validator` above or below `@staticmethod`/`@classmethod`).

### Ordering

With several hooks on one field, the pipeline runs:

1. `mode="before"` hooks, in definition order
2. The built-in `strip`
3. Type coercion
4. Built-in constraints (unless `validate=False`)
5. The inline `Field(validator=...)` hook
6. `mode="after"` hooks, in definition order

A hook returning `None` (valid only for `Optional` fields) ends the chain — later after hooks are skipped, consistent with the never-on-`None` rule.

### Errors, secrets, and inheritance

- A `ValueError`/`TypeError` from a hook is wrapped in `ConstraintViolationError` with `constraint="validator=<method name>"` and aggregates into `MultipleValidationErrors` like any other failure; other exceptions propagate unchanged.
- For sensitive fields (`SecretStr`, DSN types, collection types holding either, or `Field(sensitive=True)`, including leaves inside a `Field(sensitive=True)` nested section) any hook failure is masked generically — including `before` hooks, which see the raw plaintext — exactly like the inline `validator=` path. The `safe_message=True` opt-in described above applies in both modes.
- Hooks are inherited. Redefining a same-named method in a subclass **replaces** that hook; redefining it without the decorator removes it. The parent class's hooks are never affected, and hooks survive a field being redeclared with a fresh `Field(...)` (whose other parameters reset per redeclaration).
- A decorator naming a field that doesn't exist (on the class or any base) fails at class definition time with a `ValueError`.
- A hook wrapped in `@property` (or any descriptor hiding the decorated function) fails at class definition time with a `TypeError` — it would otherwise silently wire nothing. Supported forms are a plain method, `@staticmethod`/`@classmethod`, or a module-level function assigned in the class body.

!!! warning "An override silently removes inherited hooks"
    The **method name is the registration identity**. A subclass that defines any same-named method removes the parent's registration — regardless of which field it targeted — even when the new method is undecorated or registered for a *different* field. Security-relevant hooks (e.g. rejecting weak secrets) must be re-registered on every override, or the check silently stops running for the subclass.

---

## Cross-Field Validation with `post_load`

Constraints and per-field `validator` hooks see one value at a time. For invariants that span several fields (`lock_lease >= 4 * heartbeat_interval`) or derived values built from multiple inputs (a replica DSN falling back to the primary), override the model-level `post_load()` hook. It runs **once after all fields load cleanly** on `load()`, `load_from_dict()`, `reload()`, and nested config loading; `with_overrides()` runs it on changed nested sections and then on the root copy. It always runs, even with `validate=False` (transformation is part of loading, same as the per-field `validator` hook). The default implementation is a no-op.

```python
from dotenvmodel import DotEnvConfig, Field, ValidationError


class WorkerConfig(DotEnvConfig):
    primary_dsn: str = Field(default="postgresql://localhost/primary")
    replica_dsn: str | None = Field(default=None)
    heartbeat_interval: int = Field(default=5, ge=1)  # seconds
    lock_lease: int = Field(default=30, ge=1)  # seconds

    def post_load(self) -> list[ValidationError] | None:
        # Fix / transform: derived value — fall back to the primary DSN.
        if self.replica_dsn is None:
            self.replica_dsn = self.primary_dsn

        # Cross-validate: invariant spanning two fields.
        if self.lock_lease < 4 * self.heartbeat_interval:
            return [
                ValidationError(
                    field_name="lock_lease",  # tag the primary field
                    value=self.lock_lease,
                    error_msg="lock_lease must be >= 4 * heartbeat_interval",
                )
            ]
        return None
```

!!! example "Valid vs Invalid"
    === "Valid"

        ```python
        config = WorkerConfig.load_from_dict({})
        # Fallback applied even though no env vars were set:
        assert config.replica_dsn == "postgresql://localhost/primary"
        ```

    === "Invalid"

        ```bash
        # .env — 10 < 4 * 5
        LOCK_LEASE=10
        ```

        ```python
        # Raises ValidationError:
        # Field 'lock_lease' validation failed:
        #   Value: 10
        #   Error: lock_lease must be >= 4 * heartbeat_interval
        #   Environment variable: LOCK_LEASE
        ```

Usage modes (combinable in one body):

| Mode | How | Use for |
|------|-----|---------|
| Fix / transform | Mutate `self`, return `None` | Derived values, fallbacks, normalization |
| Cross-validate | Return `list[ValidationError]` | Invariants spanning multiple fields |
| Continue | Log or swallow issues internally, return `None` | Non-fatal drift you only want to observe |
| Fatal | `raise` | Unexpected/programming errors — an exception that is neither `ValidationError` nor `MultipleValidationErrors` propagates unchanged (never wrapped or aggregated), even from a nested hook |

Semantics:

- Return `None` or `[]` → success. One returned error → raised directly, its exact type preserved (e.g. `ConstraintViolationError`). Several → raised as `MultipleValidationErrors`.
- Returned errors are the same `ValidationError` objects field validation produces, so introspection is uniform: iterating `MultipleValidationErrors.errors` yields `field_name`, `env_var_name`, `value`, and `error_msg` per error, whether the failure came from a constraint, a per-field `validator`, or `post_load`. See [Error Handling](error-handling.md).
- The hook runs **only when every field loaded cleanly** — cross-field checks always see **coerced** values; constraint validation has also been applied unless you loaded with `validate=False` (which skips constraints but still runs the hook). A nested config's hook fires when the nested instance finishes loading, before the parent's hook; its returned errors flatten into the parent's collection. A `ValidationError` or `MultipleValidationErrors` **raised** (rather than returned) by a nested hook is treated the same way — its errors join the parent's collection like nested field failures: a single collected error is re-raised as-is (a solo raised `MultipleValidationErrors` surfaces as its bare member), several aggregate into `MultipleValidationErrors`.
- **Hook-author contract:** tag each returned error with the *primary* field name (`lock_lease` above) and reference the other participating fields in `error_msg`. `env_var_name` defaults to the uppercased field name if not passed.

Because load state is committed before `post_load()` runs, the hook can also read `self.is_loaded`, `self.fields_set`, `self.field_sources`, and `self.field_env_vars` to tell a value someone configured from one that fell back to its default, and to see which alias supplied it. `self.loaded_with()` is available for the same reason: it returns the resolved load parameters of the load in progress, on the root and on every nested section, and raises `RuntimeError` for an instance built by `load_from_dict()`. Provenance records the incoming load or override layer and does not track subsequent in-place attribute mutations inside `post_load()`. A nested section's hook sees that section's own leaf-local maps, never the parent's:

```python
import logging

from dotenvmodel import DotEnvConfig, Field

logger = logging.getLogger(__name__)


class ServiceConfig(DotEnvConfig):
    api_key: str = Field(default="development-key", alias=("SERVICE_API_KEY", "LEGACY_API_KEY"))

    def post_load(self) -> None:
        if "api_key" not in self.fields_set:
            logger.warning("api_key was not configured; using the development default")
        elif self.field_env_vars["api_key"] == "LEGACY_API_KEY":
            logger.warning("api_key came from the deprecated LEGACY_API_KEY")
```

See [Inspecting Load State and Provenance](loading.md#inspecting-load-state-and-provenance) for the full contract.

!!! tip "One schema, several roles"
    A hook that has to behave differently per deployment has three idiomatic shapes, none of which needs a context argument passed to `post_load()`: branch on `self.loaded_with().env` (or another recorded setting) inside the hook; declare role-specific settings as an `Optional[NestedConfig]` that only activates when one of its leaves is set; or subclass the config per role and override `post_load()`. A nested section's hook reports the same `LoadParams` as its root, so all three read one resolved record rather than a second source of truth.

!!! warning "Keep secrets out of error messages"
    The library applies sensitive-field redaction to per-field load errors for `SecretStr`, DSN types, collection types holding either, and `Field(sensitive=True)` fields (including leaves inside a `Field(sensitive=True)` nested section), but `post_load()` is outside that guarantee. Never embed secret values in a returned error's `value` or `error_msg`, or in exceptions raised from the hook; those propagate unmasked.

!!! note "When the hook does not run"
    `post_load()` does not run on bare `Cls()` construction (no load path is involved), and it does not run if any field fails to load. During `reload()`, both `post_load()` and instance-bound `@field_validator` methods execute against a temporary shallow staging clone whose attributes are cleared once `reload()` completes: mutations are committed to your instance only if the reload succeeds, and any failure (returned errors or a raised exception) discards the entire reload, leaving the instance as it was. Do not retain or publish `self` or bound methods of `self` in external registries, caches, or callbacks from either hook — register the instance after `load()`/`reload()` returns instead. Because the clone is shallow, in-place mutation of an already-shared object (a mutable custom attribute, a slot value, or a `default_factory` returning a shared object) is not rolled back.

!!! tip "Pattern lineage"
    The hook follows pydantic's `model_validator(mode="after")` (run after all fields validate; mutate and return `self`) and the zod/t3-env final-schema `.transform()` pattern (one post-hook that can both transform values and accumulate multiple issues).

!!! warning "Pydantic validators are rejected"
    Pydantic validator decorators are not honoured by `DotEnvConfig`, so they would silently never run. Defining `@pydantic.model_validator` or `@pydantic.field_validator` raises `TypeError` at class definition time; use `post_load()` for model-wide validation or `dotenvmodel.field_validator` for field hooks.

    Other Pydantic decorators (`@pydantic.computed_field`, `@pydantic.field_serializer`, `@pydantic.model_serializer`) are not rejected at class definition time, but they are **not** honoured by `DotEnvConfig` either — they remain silently inert.

---

## Collection Size Constraints

The `min_items` and `max_items` parameters constrain the number of items in `list`, `set`, `tuple`, and `dict` fields.

```python
class Config(DotEnvConfig):
    # At least one host required
    allowed_hosts: list[str] = Field(
        default_factory=list,
        min_items=1,
    )

    # At most 10 IPs
    allowed_ips: list[str] = Field(
        default_factory=list,
        max_items=10,
    )

    # Between 1 and 5 tags
    tags: list[str] = Field(
        default_factory=list,
        min_items=1,
        max_items=5,
        separator=";",
    )
```

!!! example "Valid vs Invalid"
    === "Valid"

        ```bash
        # .env
        ALLOWED_HOSTS=localhost,example.com
        ALLOWED_IPS=10.0.0.1,10.0.0.2
        TAGS=web;api;backend
        ```

        ```python
        config = Config.load()  # All validations pass
        ```

    === "Invalid"

        ```bash
        # .env
        ALLOWED_HOSTS=         # empty, violates min_items=1
        ALLOWED_IPS=1.1.1.1,2.2.2.2,3.3.3.3,4.4.4.4,5.5.5.5,6.6.6.6,7.7.7.7,8.8.8.8,9.9.9.9,10.10.10.10,11.11.11.11  # 11 items, violates max_items=10
        TAGS=a;b;c;d;e;f       # 6 items, violates max_items=5
        ```

        ```python
        # Raises MultipleValidationErrors (allowed_hosts, allowed_ips, and tags fail).
        # The allowed_hosts entry reads:
        # Field 'allowed_hosts' violates constraint.
        # Value: []
        # Constraint: min_items=1
        # Error: Collection must have at least 1 items (got 0)
        ```

---

## UUID Version

The `uuid_version` parameter requires a `UUID` field to be a specific version (`1`, `3`, `4`, or `5`).

```python
from uuid import UUID
from dotenvmodel import DotEnvConfig, Field


class Config(DotEnvConfig):
    # Must be a version 4 UUID
    tenant_id: UUID = Field(uuid_version=4)

    # Must be a version 1 UUID
    request_id: UUID = Field(uuid_version=1)
```

!!! example "Valid vs Invalid"
    === "Valid"

        ```bash
        # .env (version 4 UUID for tenant_id, version 1 UUID for request_id)
        TENANT_ID=550e8400-e29b-41d4-a716-446655440000
        REQUEST_ID=a0eebc99-9c0b-11ee-8e8f-1b4e4d5c6f00
        ```

        ```python
        config = Config.load()
        assert config.tenant_id.version == 4
        assert config.request_id.version == 1
        ```

    === "Invalid"

        ```bash
        # .env (tenant_id is a version 1 UUID, but the field requires version 4)
        TENANT_ID=a0eebc99-9c0b-11ee-8e8f-1b4e4d5c6f00
        REQUEST_ID=a0eebc99-9c0b-11ee-8e8f-1b4e4d5c6f00
        ```

        ```python
        # Raises ConstraintViolationError:
        # Field 'tenant_id' violates constraint.
        # Value: UUID('a0eebc99-9c0b-11ee-8e8f-1b4e4d5c6f00')
        # Constraint: uuid_version=4
        # Error: UUID must be version 4 (got version 1)
        ```

---

## Combining Constraints

You can combine multiple constraints on a single field. All constraints are checked, and the first violation raises a `ConstraintViolationError`.

```python
class Config(DotEnvConfig):
    # Numeric range + choices
    port: int = Field(default=8000, ge=1, le=65535, choices=[80, 443, 8000, 8080])

    # String length + regex + choices
    env: str = Field(
        default="dev",
        min_length=2,
        max_length=10,
        choices=["dev", "test", "staging", "prod"],
    )

    # Collection size + custom separator
    allowed_origins: list[str] = Field(
        default_factory=list,
        min_items=1,
        max_items=10,
        separator="|",
    )
```

---

## Error Handling

When validation fails, dotenvmodel raises a `ConstraintViolationError` (a subclass of `ValidationError`). If multiple fields fail simultaneously, all errors are collected and raised together as a `MultipleValidationErrors` exception.

`with_overrides()` reports overrides the same way. A single invalid override raises the specific `ValidationError` subclass directly. Several failures, across overridden fields, an activated optional section, and the `post_load()` hooks of the branches that changed, are raised together as `MultipleValidationErrors` in traversal order. A nested section whose own fields or descendants failed does not run its `post_load()`, while an unaffected sibling section with overrides still runs its hook, so a cross-field check never sees a partly failed branch. A structural mistake already present at call time, such as an unknown field name, a non-mapping nested value, or an unusable existing target, raises `TypeError` or `ValueError` before any value is applied. A leaf hook that later deletes or replaces a targeted section fails at that target with the same structural error. Neither kind appears in the aggregate.

```python
from dotenvmodel import (
    DotEnvConfig,
    Field,
    ConstraintViolationError,
    MultipleValidationErrors,
)


class Config(DotEnvConfig):
    port: int = Field(ge=1, le=65535)
    host: str = Field(min_length=3)


try:
    config = Config.load_from_dict({"PORT": "99999", "HOST": "ab"})
except ConstraintViolationError as e:
    print(f"Field: {e.field_name}")
    print(f"Constraint: {e.constraint}")
    print(f"Error: {e.error_msg}")
except MultipleValidationErrors as e:
    for error in e.errors:
        print(f"  - {error.field_name}: {error.error_msg}")
```

See the [Error Handling guide](error-handling.md) for the full exception hierarchy and catching patterns.

---

## See Also

- [Field Definitions](fields.md) — all `Field()` parameters
- [Supported Types](types.md) — which types support which constraints
- [Error Handling](error-handling.md) — exception hierarchy and error messages
- [Validation API](../api-reference/validation.md) — auto-generated API reference
