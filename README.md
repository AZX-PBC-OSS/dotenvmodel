# dotenvmodel

> Type-safe environment configuration with automatic .env file loading

**dotenvmodel** is a Python library that provides type-safe environment configuration with automatic `.env` file loading. It combines the familiar developer experience of Pydantic-style field definitions with intelligent `.env` file cascading inspired by Node.js dotenv patterns.

## Features

- **Minimal Dependencies**: Two dependency-free runtime libraries (`python-dotenv`, `typing-extensions`)
- **Type Safety**: Full type hint support with automatic type coercion
- **Rich Type Support**: UUID, Decimal, datetime, date, timedelta, SecretStr, HttpUrl, PostgresDsn, RedisDsn, custom `BaseDsn` subclasses, Json[T], `Literal` (string, int, bool, Enum, and bytes members), disjoint `Literal | Scalar` unions, and PEP 695 / `typing_extensions` type aliases
- **Developer Experience**: Intuitive Pydantic-style API
- **Smart .env Loading**: Automatic cascading of `.env`, `.env.local`, `.env.{env}`, `.env.{env}.local` files, plus a standalone `read_env_file(path)` for one explicit file without the cascade
- **Configuration Reload**: Reload configuration at runtime without creating new instances
- **Configuration Documentation**: Generate docs in multiple formats (table, markdown, JSON, HTML, dotenv) with `describe()`
- **.env.example Generation**: Automatically generate `.env.example` files with type hints, constraints, and examples
- **File Export**: Save documentation directly to files for integration with build tools and wikis
- **Environment Prefixes**: Class-level `env_prefix` to namespace environment variables
- **Environment Selector**: Class-level `env_selector_var` names the variable that picks the cascade environment (`APP_ENV`) instead of sharing the process-wide `ENV`
- **Unknown-Key Policy**: Class-level `extra_policy` (`ignore`/`warn`/`forbid`) reports stray or misspelled variables selected for the load's unknown-key scan, with `extra_ignored_vars` exempting known non-field names, `extra_ignored_prefixes` exempting whole shared namespaces, and `extra_policy_scope` limiting the check to the `.env` files while the process environment still supplies values
- **Multi-Config Diagnostics**: `find_unknown_env_vars()` scans the `.env` cascade and process environment across several config classes at once and reports the variables none of them reads, with source attribution and typo suggestions; `inspect_env_vars()` returns the full names-only recognized / ignored / unknown report
- **Validation**: Bound constraints (ge, le, gt, lt) for numeric and temporal (`timedelta`, `datetime`, `date`) fields, exact numeric divisibility (`multiple_of`), string constraints (reject_blank, min_length, max_length, regex, starts_with, ends_with), choice validation, custom validator hooks — inline `Field(validator=...)` or the `@field_validator` decorator with before/after modes — a model-level `post_load` hook for cross-field validation, and collection size constraints (min_items, max_items)
- **String Stripping**: Per-field and class-level whitespace/char-set/regex stripping of raw values before coercion
- **Clear Error Messages**: Helpful validation errors that guide you to fixes
- **Optional Logging**: Built-in logging support to debug configuration loading
- **Zero Runtime Overhead**: All validation happens at startup/load time

## Installation

```bash
pip install dotenvmodel
```

Or with uv:

```bash
uv add dotenvmodel
```

## Quick Start

```python
from dotenvmodel import DotEnvConfig, Field


class AppConfig(DotEnvConfig):
    # Required fields (Pydantic-style)
    database_url: str = Field(...)
    api_key: str = Field(...)

    # Optional with defaults
    debug: bool = Field(default=False)
    port: int = Field(default=8000, ge=1, le=65535)
    workers: int = Field(default=4, ge=1, le=16)

    # Collection types
    allowed_hosts: list[str] = Field(default_factory=list)


# Load configuration from .env files
config = AppConfig.load(env="dev")

# Access configuration with full type safety and IntelliSense
print(f"Connecting to {config.database_url}")  # config.database_url: str
print(f"Running on port {config.port}")  # config.port: int
print(f"Debug mode: {config.debug}")  # config.debug: bool

# Generate documentation for your configuration
print(AppConfig.describe())
```

## Type Safety and IntelliSense

**dotenvmodel provides full type safety** - your IDE and type checkers (mypy, pyright) understand the types of your configuration fields:

```python
class AppConfig(DotEnvConfig):
    database_url: str = Field()
    port: int = Field(default=8000)
    debug: bool = Field(default=False)


config = AppConfig.load()

# ✅ Type checkers know these types:
db_url: str = config.database_url  # ✅ Correct: str = str
port_num: int = config.port  # ✅ Correct: int = int
is_debug: bool = config.debug  # ✅ Correct: bool = bool

# ❌ Type checker errors:
wrong: int = config.database_url  # ❌ Error: str is not compatible with int
wrong: str = config.debug  # ❌ Error: bool is not compatible with str
```

Your IDE will provide:

- **Autocomplete** for all config fields
- **Type hints** showing field types
- **Error detection** for type mismatches
- **Go to definition** support

## Supported Types

### Basic Types

**String**
```python
class Config(DotEnvConfig):
    name: str = Field()
    # Environment: NAME=myapp
    # Result: config.name == "myapp"
```

**Integer**
```python
class Config(DotEnvConfig):
    port: int = Field(default=8000)
    # Environment: PORT=3000
    # Result: config.port == 3000 (int)
```

**Float**
```python
class Config(DotEnvConfig):
    timeout: float = Field(default=30.0)
    # Environment: TIMEOUT=60.5
    # Result: config.timeout == 60.5 (float)
```

**Boolean**

Supports multiple formats for true/false values:

```python
class Config(DotEnvConfig):
    debug: bool = Field(default=False)


# True values: "true", "1", "yes", "on", "t", "y" (case-insensitive)
# False values: "false", "0", "no", "off", "f", "n" (case-insensitive)
# An empty or whitespace-only value (DEBUG=, DEBUG="   ") is unset: a required
# bool raises MissingFieldError, a bool with a default keeps that default.
```

**Literal**
```python
from typing import Literal


class Config(DotEnvConfig):
    mode: Literal["fast", "slow"] = Field(default="slow")
    replicas: Literal[2, 3] = Field(default=2)
    # Environment: MODE=fast, REPLICAS=3
    # Result: config.mode == "fast", config.replicas == 3 (int)
```

Non-string members match by exact type: `int` members parse the value, `bool` members accept the boolean spellings, `Enum` members match by value or name, `bytes` members compare the UTF-8 encoding. A value matching members of more than one type (`Literal[1, True]` with `"1"`) raises `TypeCoercionError` instead of guessing. A blank value on a defaulted, non-`Optional` `Literal` resolves the default; a required one raises. See [Literal Types](docs/guides/types.md#literal-types).

**Disjoint `Literal | Scalar` unions**
```python
from datetime import timedelta
from typing import Literal


class Config(DotEnvConfig):
    workers: int | Literal["auto"] = Field(default="auto", ge=1)
    timeout: timedelta | Literal["never"] | None = Field(default=None)
    # Environment: WORKERS=auto or WORKERS=8, TIMEOUT=never or TIMEOUT=PT30S
```

A union may pair `Literal` sentinels with one `int`, `float`, `Decimal`, `bool`, `date`, `datetime`, `timedelta`, `UUID`, or non-sensitive `Enum` scalar. Declarations where both arms could accept the same value are rejected, so loading is order-independent. See [Disjoint Literal Unions](docs/guides/types.md#disjoint-literal-unions).

**Path**
```python
from pathlib import Path


class Config(DotEnvConfig):
    config_path: Path = Field(default=Path("/etc/app"))
    # Environment: CONFIG_PATH=/opt/myapp/config
    # Result: config.config_path == Path("/opt/myapp/config").resolve()

    # Paths are resolved by default (expanduser + resolve):
    # ~/logs becomes /home/user/logs
    # ./output becomes /cwd/output
    # To keep paths raw, use resolve_path=False:
    log_dir: Path = Field(resolve_path=False)

    # Require a regular file or a directory:
    certificate: Path = Field(require_file=True)
    data_dir: Path = Field(require_dir=True)

    # Anchor relative values to the load's env_dir rather than the cwd:
    cache_dir: Path = Field(resolve_relative_to="env_dir")
```

### Collection Types

**List**
```python
class Config(DotEnvConfig):
    # List of strings
    hosts: list[str] = Field(default_factory=list)
    # Environment: HOSTS=localhost,example.com,*.example.com
    # Result: config.hosts == ["localhost", "example.com", "*.example.com"]

    # List of integers
    ports: list[int] = Field(default_factory=list)
    # Environment: PORTS=8000,8001,8002
    # Result: config.ports == [8000, 8001, 8002]

    # Custom separator
    tags: list[str] = Field(default_factory=list, separator=";")
    # Environment: TAGS=web;api;backend
    # Result: config.tags == ["web", "api", "backend"]

    # Drop the blank items a leading, trailing, or repeated separator leaves
    clean_hosts: list[str] = Field(default_factory=list, drop_empty=True)
    # Environment: CLEAN_HOSTS=localhost,,example.com,
    # Result: config.clean_hosts == ["localhost", "example.com"]
```

**Set**
```python
class Config(DotEnvConfig):
    roles: set[str] = Field(default_factory=set)
    # Environment: ROLES=admin,user,admin
    # Result: config.roles == {"admin", "user"}
```

**Tuple**
```python
class Config(DotEnvConfig):
    coordinates: tuple[str, ...] = Field()
    # Environment: COORDINATES=x,y,z
    # Result: config.coordinates == ("x", "y", "z")
```

**Dictionary**
```python
class Config(DotEnvConfig):
    headers: dict[str, str] = Field(default_factory=dict)
    # Environment: HEADERS=Content-Type=application/json,Accept=*/*
    # Result: config.headers == {"Content-Type": "application/json", "Accept": "*/*"}
```

### Advanced Types

**UUID**
```python
from uuid import UUID


class Config(DotEnvConfig):
    tenant_id: UUID = Field()
    # Environment: TENANT_ID=550e8400-e29b-41d4-a716-446655440000
    # Result: config.tenant_id == UUID('550e8400-e29b-41d4-a716-446655440000')
```

**Decimal (for precise arithmetic)**
```python
from decimal import Decimal


class Config(DotEnvConfig):
    price: Decimal = Field()
    tax_rate: Decimal = Field(ge=Decimal("0"), le=Decimal("1"))
    # Environment: PRICE=19.99, TAX_RATE=0.0825
    # Result: config.price == Decimal('19.99')
```

**Datetime, Date, and Timedelta**
```python
from datetime import date, datetime, timedelta


class Config(DotEnvConfig):
    created_at: datetime = Field()
    # Environment: CREATED_AT=2025-01-15T10:30:00
    # Result: config.created_at == datetime(2025, 1, 15, 10, 30, 0)

    released_on: date = Field()
    # Environment: RELEASED_ON=2025-01-15
    # Result: config.released_on == date(2025, 1, 15)

    cache_ttl: timedelta = Field()
    # Environment: CACHE_TTL=1h30m  (or: 5400 for seconds)
    # Result: config.cache_ttl == timedelta(hours=1, minutes=30)
    # Supports: ms, s, m, h, d, w
```

**SecretStr (hide sensitive data)**
```python
from dotenvmodel.types import SecretStr


class Config(DotEnvConfig):
    api_key: SecretStr = Field(min_length=32)
    password: SecretStr = Field()
    # Hides value in logs and repr


config = Config.load()
print(config.api_key)  # **********
print(config.api_key.get_secret_value())  # 'actual-secret-key'
```

**Sensitive plain fields (`Field(sensitive=True)`)**
```python
class Credentials(DotEnvConfig):
    token: str = Field(min_length=32)


class Config(DotEnvConfig):
    webhook_secret: str = Field(sensitive=True, min_length=32)
    # Errors, repr(config), describe(), and .env.example mask the value;
    # config.webhook_secret stays a plain str at runtime.

    creds: Credentials = Field(default_factory=Credentials, sensitive=True)
    # Sensitive nested sections propagate sensitive=True down to every leaf.
```

Setting `Field(sensitive=True)` on a nested `DotEnvConfig` section marks every leaf below it across errors, `repr()`, `iter_fields()`, `iter_sensitive_values()`, `describe()`, and `.env.example`, while keeping public mounts of the same section class unmasked. An extracted child (`config.creds`) retains that inherited sensitivity on `repr()`, `iter_sensitive_values()`, `reload()`, and `with_overrides()`, inactive optional sensitive defaults return owned schema copies without mutating shared instances, and Pydantic JSON serialization fails closed if an extracted or grafted sensitive child is dumped outside a `sensitive=True` field. See [Nested Sections](docs/guides/fields.md#nested-sections) and [Pydantic v2 Integration](docs/guides/types.md#pydantic-v2-integration).

The flag is a display and error-path guarantee only: `dict()`, `post_load()` values, and traceback frame locals still hold the plaintext. See [SECURITY.md](SECURITY.md).

**URL and DSN Types**
```python
from dotenvmodel.types import HttpUrl, PostgresDsn, RedisDsn


class Config(DotEnvConfig):
    api_url: HttpUrl = Field()
    # Environment: API_URL=https://api.example.com/v1
    # Validates scheme, provides parsed components

    database_url: PostgresDsn = Field()
    # Environment: DATABASE_URL=postgresql://user:pass@localhost:5432/db

    redis_url: RedisDsn = Field()
    # Environment: REDIS_URL=redis://localhost:6379/0


# URL types work like strings but provide properties:
config = Config.load()
print(config.api_url.host)  # 'api.example.com'
print(config.api_url.port)  # None (no explicit port in the URL)
print(config.database_url.database)  # 'db'
print(config.redis_url.database)  # 0
```

**JSON Parsing**
```python
from dotenvmodel.types import Json


class Config(DotEnvConfig):
    feature_flags: Json[dict[str, bool]] = Field()
    # Environment: FEATURE_FLAGS={"new_ui": true, "beta_api": false}

    allowed_roles: Json[list[str]] = Field()
    # Environment: ALLOWED_ROLES=["admin", "user", "guest"]


config = Config.load()
assert config.feature_flags == {"new_ui": True, "beta_api": False}
```

A delimited collection that receives a JSON array string logs one value-free warning recommending `Json[list]`, since `list[str]` parses `ALLOWED_ROLES=["admin", "user"]` into literal bracket-and-quote items. The warning names the field, its environment variable, the container kind, and the separator — never the value — so it is safe on a sensitive field.

### Optional Types

Optional types automatically default to `None` when declared with `Field()` or a bare annotation (no explicit default). Pass `Field(...)`, `Required`, or bare `...` to keep an `Optional` field required instead:

```python
from typing import Optional


class Config(DotEnvConfig):
    # These automatically default to None (no need for explicit default=None)
    optional_value: str | None = Field()
    optional_port: int | None = Field()

    # Using Optional from typing also works
    optional_name: Optional[str] = Field()

    # You can still provide explicit defaults if needed
    optional_with_default: str | None = Field(default="custom")

    # Explicitly required Optional field — raises MissingFieldError when absent
    required_optional: str | None = Field(...)
```

### Type Aliases

Field annotations may be PEP 695 type aliases (`type Port = int`) or `typing_extensions.TypeAliasType` objects. The alias is transparent everywhere the underlying type would be — loading, coercion, constraints, sensitive-value redaction, `describe()`, and `.env.example` generation — including generic aliases (`type Id[T] = T`), chained aliases, aliases inside collections, `Optional`, and `Json[...]` payloads, and nested config sections reached through an alias. A self-referential alias fails with a clear resolution error instead of hanging. See [Type Aliases](docs/guides/types.md#type-aliases).

```python
type Port = int


class Config(DotEnvConfig):
    env_prefix = "APP_"
    port: Port = Field(default=8000)
    # Environment: APP_PORT=9000
    # Result: config.port == 9000 (int)
```

## Field Definitions

### Defining Required Fields

```python
from dotenvmodel import DotEnvConfig, Field, Required


class Config(DotEnvConfig):
    # Method 1: Pydantic-style Field(...) - Recommended
    api_key: str = Field(...)

    # Method 2: Field() with no default - Also works
    database_url: str = Field()

    # Method 3: Required sentinel - Alternative
    secret: str = Required
```

All three methods work identically for non-`Optional` fields and have no type checker issues. On an `Optional[T]` (or `T | None`) annotation, `Field(...)`, `Required`, and bare `...` keep the field required, whereas `Field()` with no arguments defaults to `None`. We recommend **`Field(...)`** as it's consistent with Pydantic's API and makes requiredness explicit for every annotation.

### Optional Fields with Defaults

```python
class Config(DotEnvConfig):
    # Simple default
    port: int = Field(default=8000)

    # Default factory for mutable defaults
    hosts: list[str] = Field(default_factory=list)
    tags: dict[str, str] = Field(default_factory=dict)
```

A `str` default for a non-`str` field type is **coerced to the declared type and validated at load** — e.g. a `bool` default of `'false'` becomes `False`, a `SecretStr` default becomes a masked `SecretStr`, and a `PostgresDsn` default is validated (a bad scheme raises at load) with its password redacted in `repr`. Non-`str` defaults (e.g. `int 8000`, `default_factory=list`) and `str` defaults for `str`-typed fields are left untouched. Constraints fire on the coerced default just as they do on env-provided values.

### Field Aliases

Use a different environment variable name than the field name:

```python
class Config(DotEnvConfig):
    # Field name: postgres_dsn
    # Environment variable: DATABASE_URL
    postgres_dsn: str = Field(alias="DATABASE_URL")

    # Field name: api_token
    # Environment variable: SECRET_TOKEN
    api_token: str = Field(alias="SECRET_TOKEN")
```

### Field Descriptions

Document your fields for better maintainability:

```python
class Config(DotEnvConfig):
    timeout: float = Field(default=30.0, description="Request timeout in seconds")
```

### Field Examples

Declare a public placeholder for a field. It appears in the `Example` column of the table, markdown, and HTML formats, as an `"example"` key in JSON, and as a comment line in `.env.example`:

```python
class Config(DotEnvConfig):
    api_url: str = Field(example="https://api.example.com/v1")
    api_key: SecretStr = Field(default=SecretStr("change_me"), example="sk-your-key-here")
```

An example is documentation, never a runtime value: it never pre-fills a required variable's active `VAR=` line, and on a sensitive field with a masked default it replaces the generic `your_secret_here` placeholder. Output is unchanged when no field declares one. See [Examples and Placeholders](docs/guides/configuration-docs.md#examples-and-placeholders) for how each format renders it.

### String Stripping

Raw environment values often come with stray whitespace or wrapping quotes. Use `strip` to clean string-like values (`str`, `SecretStr`, their `Optional` forms, `str` subclasses like `HttpUrl`, and `Literal["a", "b"]` fields whose every member is `str`) **before** coercion and validation:

```python
import re


class Config(DotEnvConfig):
    # Whitespace strip: "  hello  " -> "hello"
    name: str = Field(strip=True)

    # Char-set strip (str.strip(chars) semantics): ",'hello'," -> "hello"
    tag: str = Field(strip=",'\"")

    # Regex strip: removes every match, anywhere in the string
    key: SecretStr = Field(strip=re.compile(r"^['\"]+|['\"]+$"))
```

Set `strip_strings = True` on the class to strip every string-like field by default, and opt out per field with `strip=False`:

```python
class Config(DotEnvConfig):
    strip_strings = True

    name: str = Field()  # stripped (inherits class setting)
    literal: str = Field(strip=False)  # per-field override wins
```

Stripping is value processing, not validation: it runs even with `validate=False`, and constraints see the stripped value (e.g. `min_length` checks the final length, and a whitespace-only value for an `Optional[str]` field strips to `""`, which maps to `None`). A value that already is a declared `Literal` or `Enum`/`StrEnum` member is taken verbatim instead, so a whitespace-bearing member stays reachable under `strip_strings = True`.

For `SecretStr` fields, `strip` runs **before** `url_unquote`. With `strip=True`, only literal whitespace is removed, so percent-encoded whitespace such as `%20` survives unchanged and is decoded to a space afterwards. Use a `re.Pattern` strip matching the percent-encoded form if you need to remove it before decoding.

> **Warning — use linear-time regex patterns.** Both the `regex` constraint and `strip` with an `re.Pattern` run developer-supplied patterns against env values, which can be operator-controlled. Avoid patterns with nested quantifiers (e.g. `(a+)+`, `(a*)*`) that can cause catastrophic backtracking (ReDoS). Prefer anchored, linear-time patterns.

### Secret Value Fidelity

Two tri-state options disable dotenvmodel's secret-altering transformations, each with a class-level default and a per-field pin:

```python
class Config(DotEnvConfig):
    url_unquote_secrets = False  # keep SecretStr values percent-encoded
    interpolate_values = True  # default: resolve ${VAR} references

    api_key: SecretStr = Field()  # "p%40ss" stays encoded
    encoded_key: SecretStr = Field(url_unquote=True)  # this one is URL-encoded
    signing_key: SecretStr = Field(interpolate=False)  # "${...}" stays literal
```

`interpolate=False` suppresses `${VAR}` resolution in the field's `.env` value **and** in its literal string default; process-environment values, `load_from_dict()` values, and `default_factory` results are never interpolated. Both settings resolve per load against the class being loaded: a subclass inherits them, and a nested config section inherits the enclosing section's values unless it declares its own.

Fidelity starts from `python-dotenv`'s parsed value — `.env` quotes, escape sequences, `export` prefixes, and inline comments are processed by `python-dotenv` before dotenvmodel sees the string, so quote `.env` values where dotenv syntax would otherwise consume comments or escapes (for example, `'pass #word'` or `'a\nb'`). Stripping also remains independent: set `Field(strip=False)` when leading or trailing whitespace is significant, including when `strip_strings = True` is enabled on the class. See [Secret Value Fidelity](docs/guides/fields.md#secret-value-fidelity) and [Opting Out of Interpolation](docs/guides/loading.md#opting-out-of-interpolation) in the guides.

## Validation

> **Note — empty vs missing:** `Optional[T]` fields that are not explicitly required map missing **and** empty values to `None` and skip constraints (whereas an explicitly required `Optional[T]` declared with `Field(...)`, `Required`, or bare `...` raises `MissingFieldError` on an empty value — or on whitespace normalized to empty for a non-string scalar), while plain `str` preserves empty strings as real values. For every other non-`Optional` field an empty value counts as unset at field resolution time: a required scalar (including `bool`) raises `MissingFieldError`, a defaulted scalar resolves its default (which is then validated), and collections — including `Json[list]`/`Json[dict]`, variadic `tuple[T, ...]`, and `tuple[()]` — become their empty collection, except fixed-length tuples (`tuple[T1, T2, ...]`), which enforce their exact element count and raise `TypeCoercionError` on `""`. A **whitespace-only** value (`"   "`, `"\t\n"`) takes the same unset path for non-`Optional` non-string scalars (`bool`, `int`, `float`, `Decimal`, `UUID`, `datetime`, `date`, `timedelta`, `Path`, bare `Json`, and scalar `Json[T]`) and resolves a non-required `Optional` one to `None` (or raises `MissingFieldError` when explicitly required), independently of `strip_strings`; string-like fields (`str`, `SecretStr`, DSNs) retain their configured stripping, collections retain their item/pair parsing, and `Json[list]`/`Json[dict]` retain their existing coercion without this whitespace-only unset normalization. (`Literal` and `Enum`/`IntEnum` fields follow the member-matching rules from [Literal Types](docs/guides/types.md#literal-types) and [Enum Types](docs/guides/types.md#enum-types): a defaulted, non-`Optional` one treats a blank value as unset and resolves its default — which is then validated — a required non-`Optional` one raises `TypeCoercionError`, an `Optional` one maps `""` to `None` when not explicitly required (raising `MissingFieldError` on `""` when explicitly required) and raises `TypeCoercionError` on unmatched whitespace, and a declared blank or whitespace-only member still matches first — an exact member is taken verbatim, so `strip`/`strip_strings` never rewrites it.) Across configuration layers, precedence is still presence-based: an empty or whitespace-only value in the winning layer suppresses lower layers rather than falling through to them. So "validate only if present" is spelled `str | None = Field(default=None, min_length=...)`.

### Numeric and Temporal Validation

```python
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal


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

    # Exact divisibility step
    chunk_size: int = Field(default=1024, multiple_of=256)
    price: Decimal = Field(default=Decimal("1.25"), multiple_of=Decimal("0.01"))

    # Temporal bounds: the bound family must match the field type
    cache_ttl: timedelta = Field(ge=timedelta(minutes=5))
    released_on: date = Field(ge=date(2025, 1, 1))
    starts_at: datetime = Field(gt=datetime(2025, 1, 1, tzinfo=UTC))
```

A `multiple_of` step requires an exact integer multiple of a positive number. Comparison is exact: an `int` value with an `int` step uses integer modulo, a finite `float` is read through its shortest decimal spelling (so `0.3` is a multiple of `0.1`), and a `Decimal` is judged on its exact digits and exponent — so an extreme exponent or a low-precision, trap-enabled `decimal` context cannot change the answer. Zero, negative, `NaN`, and infinite steps are rejected at declaration, `finite=False` cannot be combined with it, and a non-finite or wrong-typed value fails closed at load. See [Multiple-Of Steps](docs/guides/validation.md#multiple-of-steps).

`float` and `Decimal` fields accept `NaN`, `+inf`, and `-inf` by default. Set `allow_non_finite = False` on the class to require finite values across a config, or override one field with the tri-state `Field(finite=...)`:

```python
class Config(DotEnvConfig):
    allow_non_finite = False

    sampling_ratio: float = Field(default=1.0)  # NaN and ±inf rejected
    raw_metric: float = Field(default=1.0, finite=False)  # unbounded opt-out
```

A rejected value raises `ConstraintViolationError` with `Constraint: finite`; `None` on an `Optional[float]`/`Optional[Decimal]` field still passes, and a bounded numeric field always requires a finite value. See [Non-Finite Numbers](docs/guides/validation.md#non-finite-numbers).

### String Validation

```python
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

    # Reject empty and whitespace-only values (a 16-space value passes min_length=16)
    session_secret: SecretStr = Field(min_length=16, strip=False, reject_blank=True)

    # Combined constraints
    password: str = Field(min_length=8, max_length=128, regex=r"^(?=.*[A-Z])(?=.*[a-z])(?=.*\d).+$")
```

### Choice Validation

```python
class Config(DotEnvConfig):
    # Must be one of the specified values
    environment: str = Field(default="dev", choices=["dev", "test", "staging", "prod"])

    log_level: str = Field(
        default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    )
```

### Custom Validators

For logic that built-in constraints can't express, attach a `validator` hook. It receives the **coerced, constraint-validated** value plus a `ValidatorContext` (field name and env var name), and its return value becomes the final field value — so it can also transform:

```python
from dotenvmodel import DotEnvConfig, Field, SecretStr, ValidatorContext


def check_api_key(value: SecretStr, ctx: ValidatorContext) -> SecretStr:
    # The hook receives the coerced value: a SecretStr stays wrapped,
    # so call get_secret_value() to inspect the plaintext.
    if not value.get_secret_value().startswith("sk-"):
        # ValueError/TypeError are wrapped in ConstraintViolationError
        # and aggregate into MultipleValidationErrors like any other failure
        raise ValueError(f"{ctx.env_var_name} must start with 'sk-'")
    return value


class Config(DotEnvConfig):
    api_key: SecretStr = Field(validator=check_api_key)

    # Transform example: normalize to lowercase
    region: str = Field(default="us-east-1", validator=lambda v, ctx: v.lower())
```

Semantics to know:

- The hook receives the **coerced** value. A `SecretStr` stays wrapped — use `get_secret_value()` to inspect the plaintext.
- Runs **after** built-in constraints, on non-`None` values only, and even with `validate=False` (transformation is part of loading).
- Built-in constraints are **not** re-run on a transformed value.
- A plain `str` result from a hook is re-wrapped in a declared `SecretStr`/DSN type so the secret stays masked in `repr`; a `Field(sensitive=True)` plain-type field — and a collection field — keeps its declared type (the mask is display-only).
- Returning `None` on a non-`Optional` field raises `TypeCoercionError`.
- For sensitive fields, **any** exception from the hook is masked by default to a generic `ConstraintViolationError` with no exception chaining — the hook's message is never embedded, so a carelessly written hook can't leak the secret. A hook that can produce a secret-free message opts in by raising an exact `ValidationError`/`ConstraintViolationError` with `safe_message=True` and `value=None`; only its `error_msg` is surfaced. For non-sensitive fields, `str(e)` is embedded in the error message and the original exception is chained.
- Raise `ConstraintViolationError` directly for a fully custom message on non-sensitive fields (it passes through untouched).

Longer logic, several hooks per field, or normalization of the raw string before coercion? The `@field_validator("field_name")` decorator attaches hooks by name with `mode="before"`/`"after"` — see the [validation guide](docs/guides/validation.md#decorator-validators-field_validator) for modes, ordering, callable forms, and inheritance.

### Cross-Field Validation with `post_load`

Per-field constraints and `validator` hooks see one value at a time. For invariants that span several fields (`lock_lease >= 4 * heartbeat_interval`) or derived values built from multiple inputs (a replica DSN falling back to the primary), override the model-level `post_load()` hook. It runs **once after all fields load cleanly** on `load()`, `load_from_dict()`, `reload()`, and nested config loading; `with_overrides()` runs it on changed nested sections and then on the root copy. It always runs, even with `validate=False` (transformation is part of loading, same as the per-field `validator` hook). The default implementation is a no-op.

```python
from dotenvmodel import DotEnvConfig, Field, ValidationError


class WorkerConfig(DotEnvConfig):
    primary_dsn: str = Field(default="postgresql://localhost/primary")
    replica_dsn: str | None = Field(default=None)
    heartbeat_interval: int = Field(default=5, ge=1)  # seconds
    lock_lease: int = Field(default=30, ge=1)  # seconds

    def post_load(self) -> list[ValidationError] | None:
        # Fix/transform: derived value — fall back to the primary DSN.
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


config = WorkerConfig.load_from_dict({})
print(config.replica_dsn)  # postgresql://localhost/primary (fallback applied)

try:
    WorkerConfig.load_from_dict({"LOCK_LEASE": "10"})  # 10 < 4 * 5
except ValidationError as e:
    print(f"{e.field_name}: {e.error_msg}")
    # lock_lease: lock_lease must be >= 4 * heartbeat_interval
```

Usage modes (combinable in one body):

- **Fix / transform** — mutate `self`, return `None` (the DSN fallback above).
- **Cross-validate** — collect violations into a `list[ValidationError]` and return them (the DSN-invariant style above); the library raises them as described below.
- **Continue** — log or swallow issues internally, return `None`.
- **Fatal** — `raise`; an exception that is neither `ValidationError` nor `MultipleValidationErrors` propagates unchanged (never wrapped or aggregated), even when raised from a nested config's hook. Use `raise` for unexpected/programming errors and `return` for expected violations.

Semantics to know:

- Return `None` or `[]` → success. Return **one** `ValidationError` → raised directly, its exact type preserved (e.g. `ConstraintViolationError`). Return **several** → raised as `MultipleValidationErrors`.
- Returned errors are the same `ValidationError` objects field validation produces, so introspection is uniform whether the failure came from a constraint, a per-field `validator`, or `post_load`:

  ```python
  except MultipleValidationErrors as e:
      for err in e.errors:
          print(f"{err.field_name} ({err.env_var_name}): {err.error_msg}")
  ```

- **Hook-author contract:** tag each returned error with the *primary* field name (`lock_lease` above) and reference the other participating fields in `error_msg`. `env_var_name` defaults to the uppercased field name if not passed.
- The hook runs **only when every field loaded cleanly** — cross-field checks always see **coerced** values, constraint-validated too unless you loaded with `validate=False` (which skips constraints but still runs the hook). A nested config's hook fires when the nested instance finishes loading, before the parent's hook; its returned errors flatten into the parent's collection. A `ValidationError` or `MultipleValidationErrors` **raised** (rather than returned) by a nested hook is treated the same way — its errors join the parent's collection like nested field failures: a single collected error is re-raised as-is (a solo raised `MultipleValidationErrors` surfaces as its bare member), several aggregate into `MultipleValidationErrors`.
- `reload()` re-runs the hook against the freshly reloaded state, on an isolated staging clone. Its mutations are committed to your instance only if it succeeds; if it returns errors or raises, the whole reload is discarded and your instance keeps the state it held before.
- The hook does **not** run on bare `Cls()` construction — no load path is involved.
- The load's resolved parameters are readable inside the hook: `self.loaded_with()` returns the `LoadParams` of the load in progress for a root config and for every nested section, on `load()` and on the new record during `reload()`. It raises `RuntimeError` for an instance built by `load_from_dict()`.
- If the hook both mutates and returns errors, the load still fails and every staged mutation vanishes — on `load()`/`load_from_dict()` with the half-built instance, and on `reload()` with the staging clone. In-place mutation of an already-shared object (a mutable custom attribute, a slot value, a `default_factory` returning a shared object) is not rolled back; see the [reload atomicity note](docs/guides/loading.md#reloading-configuration).

> **Warning — keep secrets out of `post_load()` errors.** The library applies sensitive-field redaction to per-field load errors for `SecretStr`/DSN types, collections holding them, and `Field(sensitive=True)` fields (including leaves inside a `Field(sensitive=True)` nested section), but `post_load()` is outside that guarantee. Never embed secret values in a returned error's `value` or `error_msg`, or in exceptions raised from the hook; those propagate unmasked.

The pattern follows pydantic's `model_validator(mode="after")` (run after all fields validate; mutate and return `self`) and the zod/t3-env final-schema `.transform()` pattern (one post-hook that can both transform values and accumulate multiple issues).

## Loading Configuration

### Load Behavior Knobs

Six behaviors worth knowing before your first `load()`:

- **Real environment variables win over `.env` files by default.** Restore the file-first order with `override=True` or `DOTENV_OVERRIDE=true`.
- **`load()` never mutates `os.environ`.** If another part of your process needs the values in `os.environ`, the [loading guide](docs/guides/loading.md#exporting-to-the-process-environment) shows the opt-in `DotenvLayer.export_to_environ()` (existing keys win unless `override=True`) and python-dotenv's `load_dotenv()` — note `read_env_files()` has no class context, so it does not consult `env_selector_var`. For exactly one named file with none of the `.env` cascade or `DOTENV_*` knobs, use [`read_env_file(path)`](docs/guides/loading.md#reading-a-single-env-file).
- **`.local` files (`.env.local`, `.env.test.local`) are skipped when the resolved environment is `test`** — a gitignored local file must not decide test outcomes. Opt back in with `load_local=True` or `DOTENV_LOAD_LOCAL=true`.
- **A class can name its own environment selector.** `env_selector_var = "APP_ENV"` makes `load()` read `APP_ENV` ahead of `ENV`, so each prefixed config class can pick its cascade environment independently (see [The `env_selector_var` Class Setting](docs/guides/loading.md#the-env_selector_var-class-setting)).
- **String defaults interpolate `${VAR}` references at load time** (an unset reference resolves to `""`); see [Variable Interpolation](docs/guides/loading.md#variable-interpolation).
- **Programmatic overrides layer above everything.** `load(overrides={"db": {"port": 5433}})` beats the environment cascade and the defaults without mutating `os.environ`; keys are Python field names, a nested section takes a nested mapping, and the tree is validated before any dotfile is read. A bare `reload()` replays the recorded overrides, and `reload(overrides={})` clears them; see [Layered Overrides](docs/guides/loading.md#layered-overrides).

Every load behavior knob resolves through argument > environment variable > default:

| Parameter | Env var | Default |
|---|---|---|
| `env` | `ENV`, or the class's `env_selector_var` when set | `"dev"` |
| `env_dir` | `DOTENV_DIR` | current working directory |
| `override` | `DOTENV_OVERRIDE` | `False` |
| `read_dotfiles` | `DOTENV_READ_DOTFILES` | `True` |
| `read_environ` | `DOTENV_READ_ENVIRON` | `True` |
| `load_local` | `DOTENV_LOAD_LOCAL` | `True`, except `False` when env is `test` |

The complete set of knob variable names is exported as `DOTENV_KNOB_VARS`, so a test can scrub them without keeping a drifting copy of its own.

See [CHANGELOG.md](CHANGELOG.md) for release history and upgrade notes.

### From Environment Variables

```python
# Load from environment and .env files
config = AppConfig.load()

# Specify environment explicitly
config = AppConfig.load(env="prod")

# Override behavior
config = AppConfig.load(override=False)  # Env vars take precedence (default)
config = AppConfig.load(override=True)  # .env files override env vars (opt-in)

# Custom .env file directory
from pathlib import Path

config = AppConfig.load(env_dir=Path("/app/config"))
```

You can also select the environment from the `.env` files themselves — a short recipe that reads `ENV` from the base files and passes it as `env=` lives in [The `env` Parameter](docs/guides/loading.md#the-env-parameter) in the loading guide. For a class-scoped selector without any code, set `env_selector_var` (see [The `env_selector_var` Class Setting](docs/guides/loading.md#the-env_selector_var-class-setting)).

### .env File Cascading

Files are loaded in order (later files override earlier ones):

1. `.env` - Base configuration (usually gitignored)
2. `.env.local` - Local base overrides (gitignored, never committed)
3. `.env.{env}` - Environment-specific (committed to repo)
4. `.env.{env}.local` - Local environment overrides (gitignored, never committed)

**Example:**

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
# Loads in order: .env → .env.local → .env.dev → .env.dev.local
# Final DATABASE_URL: postgresql://localhost/myapp_local (from .env.local)
# Final DEBUG: true (from .env.dev)
# Final ENABLE_PROFILING: true (from .env.dev.local)
```

`${VAR}` references in `.env` values — and in string field defaults — resolve against the merged files, then the process environment; `read_environ=False` (or `DOTENV_READ_ENVIRON=false`) excludes the process environment from the interpolation bases too, leaving the merged dotfiles alone; write `${{VAR}` for a literal `${VAR}` (generated `.env.example` uses it for `Path` defaults containing `${`). The `${{` escape is a dotenvmodel-specific extension not decoded by python-dotenv or other dotenv readers, so a `.env` file relying on it is not portable to other dotenv tooling; see [Variable Interpolation](docs/guides/loading.md#variable-interpolation) and [The `read_environ` Parameter](docs/guides/loading.md#the-read_environ-parameter) in the loading guide.

A key assigned more than once inside the same file logs one `WARNING` per duplicated key — `Duplicate key 'CACHE_ENABLED' in /app/.env (lines 2, 14): the later definition wins. Remove the duplicate entry.` — naming the key, the file, and every 1-based line, never the values, which may be secrets. Cross-file overrides are normal cascading and never warn. See [Duplicate Key Warnings](docs/guides/loading.md#duplicate-key-warnings) in the loading guide.

### From Dictionary (Testing)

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

### Single Field

`load_field()` resolves one leaf field through the same cascade, section policies, coercion, constraints, and validators as `load()`, without loading anything else — useful for a bootstrap script, CLI subcommand, health check, or pre-startup hook that needs one value before the rest of the configuration can load:

```python
# A Python field path: the quick-start schema's top-level "port" field
port = AppConfig.load_field("port")
```

A nested leaf uses its exact dotted path, such as `"db.port"` when the schema declares a `db` section with a `port` field.

`load_field_with_source()` is the same lookup returning `(value, source)`, where `source` is `"environ"`, `"dotenv"`, or `"default"` — matching `load()`'s `field_sources` for an active leaf without overrides. Both methods accept `require_explicit=True` to guarantee the value did not come from the field's own default (raising `MissingFieldError` otherwise; leaf-only optional sections skip section activation, and `params=config.loaded_with()` does not replay `load(overrides=...)`), and both accept `params=` / `dotenv_layer=` to reuse one resolved snapshot across many lookups:

```python
port, source = AppConfig.load_field_with_source("port")
port = AppConfig.load_field("port", require_explicit=True)  # configured value or MissingFieldError
port = AppConfig.load_field("port", environ={"PORT": "9000"})  # resolve against a mapping
```

`environ=` replaces `os.environ` for one lookup: field values, the dotfile `${VAR}` interpolation base, and literal string defaults all resolve against the mapping alone, including a read-only `MappingProxyType`. A supplied `dotenv_layer=` is consumed verbatim instead of being re-interpolated. The mapping wins over a recorded or ambient `read_environ=False`, an empty mapping is still explicit, and pairing it with an explicit `read_environ=False` raises `ValueError`. The other load-control knobs (`ENV`, the class's `env_selector_var`, `DOTENV_DIR`, `DOTENV_OVERRIDE`, `DOTENV_READ_DOTFILES`, and `DOTENV_LOAD_LOCAL`) still resolve through the process environment — except when the mapping is paired with an explicit `read_dotfiles=False` and no `params=` record: that lookup is fully hermetic already, consulting no control knob, with unset arguments taking their documented defaults (`env="dev"`, `env_dir` the current working directory, `override=False`, `load_local` off in the `test` environment).

The field path is checked against the schema before any dotfile is read, so an unknown path, an environment variable name, or a nested section container (`"db"`) raises `ValueError` with the leaf paths that are available. Unrelated required fields are never resolved, `extra_policy` never runs, and `post_load()` hooks never run; see [Loading a Single Field](docs/guides/loading.md#loading-a-single-field).

## Logging

dotenvmodel logs through Python's standard `logging` module under the `"dotenvmodel"` logger. With no logging setup, warnings and errors still surface on stderr via Python's last-resort handler — for example, a within-file `Duplicate key` warning. A load that finds no `.env` files is normal when configuration comes from the process environment, so it logs at `INFO`. Call `configure_logging()` for the INFO/DEBUG detail (which files were read, how each field resolved) and formatted output.

### Enable Logging

```python
from dotenvmodel import configure_logging, DotEnvConfig, Field

# Enable INFO level logging
configure_logging("INFO")


class Config(DotEnvConfig):
    database_url: str = Field()


config = Config.load()
```

### Logging Output Example

```
2025-12-05 00:33:40,312 - dotenvmodel - INFO - Loading Config configuration
2025-12-05 00:33:40,312 - dotenvmodel - INFO - Loading configuration for environment: dev
2025-12-05 00:33:40,312 - dotenvmodel - INFO - Reading .env file: /home/user/myapp/.env
2025-12-05 00:33:40,313 - dotenvmodel - INFO - Reading .env file: /home/user/myapp/.env.dev
2025-12-05 00:33:40,313 - dotenvmodel - INFO - Successfully loaded 2 file(s): /home/user/myapp/.env, /home/user/myapp/.env.dev
2025-12-05 00:33:40,313 - dotenvmodel - INFO - Config configuration loaded successfully
```

### Log Levels

```python
# DEBUG - Most verbose, shows all operations
configure_logging("DEBUG")

# INFO - Shows file loading and configuration status
configure_logging("INFO")

# WARNING - Shows warnings and errors (e.g., duplicate keys, extra_policy="warn" findings)
configure_logging("WARNING")

# ERROR - Only shows errors
configure_logging("ERROR")
```

### Using Environment Variable

`DOTENVMODEL_LOG_LEVEL` chooses the level `configure_logging()` applies when called without an explicit level — call `configure_logging()` once in your entry point, then control verbosity from the environment:

```bash
export DOTENVMODEL_LOG_LEVEL=DEBUG
python your_app.py
```

### Disable Logging

```python
from dotenvmodel import disable_logging

disable_logging()
```

### Custom Logging Configuration

```python
import logging
from dotenvmodel import configure_logging, LOGGER_NAME

# Use custom format
configure_logging("INFO", format_string="[%(levelname)s] %(message)s")

# Or configure directly with standard logging
logger = logging.getLogger(LOGGER_NAME)
logger.setLevel(logging.DEBUG)
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter("%(message)s"))
logger.addHandler(handler)
```

### Integration with Application Logging

dotenvmodel uses a named logger (`"dotenvmodel"`) that integrates with the standard logging module. For structured logging or log aggregation (e.g., in FastAPI/gunicorn):

```python
import logging
from dotenvmodel import LOGGER_NAME


# Add a JSON formatter for log aggregation
class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        import json

        return json.dumps(
            {
                "logger": record.name,
                "level": record.levelname,
                "message": record.getMessage(),
            }
        )


handler = logging.StreamHandler()
handler.setFormatter(JsonFormatter())
logging.getLogger(LOGGER_NAME).addHandler(handler)
```

## Configuration Methods

### Access as Dictionary

```python
config = AppConfig.load()
config_dict = config.dict()
# {'database_url': 'postgresql://...', 'debug': True, 'port': 8000}
```

### Get Method with Default

```python
config = AppConfig.load()
timeout = config.get("timeout", 30)  # Returns 30 if timeout not set
```

### String Representation

```python
config = AppConfig.load()
print(repr(config))
# AppConfig(database_url='postgresql://...', debug=True, port=8000)
```

### Reload Configuration

Reload configuration from environment variables without creating a new instance:

```python
# Load initial configuration
config = AppConfig.load(env="dev")
print(config.port)  # 8000

# Later, when environment variables change...
os.environ["PORT"] = "9000"

# Reload the configuration
config.reload()
print(config.port)  # 9000

# Reload reuses the original parameters by default
config = AppConfig.load(env="dev", override=True)
config.reload()  # Reuses env="dev", override=True (and every other recorded parameter)

# Override any parameter during reload
config.reload(env="prod")  # Switch to production environment
```

The `reload()` method:

- Reloads all fields from environment variables and .env files
- By default, reuses the same six recorded parameters (`env`, `override`, `env_dir`, `read_dotfiles`, `read_environ`, `load_local`) from the original `load()` call and replays any overrides it recorded; `reload(overrides={...})` replaces them and `reload(overrides={})` clears them
- Allows overriding any parameter by passing new values
- Validates all fields and raises errors if validation fails
- Fails atomically: a reload that raises leaves every field binding, custom-attribute binding, `__slots__` binding, and recorded parameter unchanged — the reload is staged on a clone and committed only after `post_load()` succeeds (see [Reloading Configuration](docs/guides/loading.md#reloading-configuration) for the shared-object boundary)
- Returns the same instance (useful for method chaining)

## Configuration Documentation

Generate human-readable documentation for your configuration classes using the `describe()` method. This is useful for:

- **Creating documentation** for your team
- **Generating `.env.example` files** automatically
- **Validating configuration** in CI pipelines
- **Onboarding new developers** quickly

### Generate Documentation for a Single Config

```python
from dotenvmodel import DotEnvConfig, Field


class AppConfig(DotEnvConfig):
    database_url: str = Field(description="PostgreSQL connection string")
    port: int = Field(default=8000, ge=1, le=65535, description="Server port")
    debug: bool = Field(default=False, description="Enable debug mode")
    workers: int = Field(default=4, ge=1, le=16, description="Number of worker processes")


# Generate ASCII table (default)
print(AppConfig.describe())
```

Output:

```
AppConfig
=========

+--------------+------+----------+---------+------------------------------+----------------+
| ENV Variable | Type | Required | Default | Description                  | Constraints    |
+--------------+------+----------+---------+------------------------------+----------------+
| DATABASE_URL | str  | Yes      | -       | PostgreSQL connection string | -              |
| PORT         | int  | No       | 8000    | Server port                  | ge=1, le=65535 |
| DEBUG        | bool | No       | False   | Enable debug mode            | -              |
| WORKERS      | int  | No       | 4       | Number of worker processes   | ge=1, le=16    |
+--------------+------+----------+---------+------------------------------+----------------+
```

### Output Formats

**ASCII Table (default)** - Best for terminal output and logging:

```python
print(AppConfig.describe(output_format="table"))
```

**Markdown** - Perfect for README files and documentation:

```python
# Generate markdown documentation
docs = AppConfig.describe(output_format="markdown")

# Save to file
with open("CONFIG.md", "w") as f:
    f.write(docs)
```

**JSON** - Ideal for CI validation and programmatic processing:

```python
import json

# Get configuration schema as JSON
config_spec = AppConfig.describe(output_format="json")
data = json.loads(config_spec)

# Use for validation, code generation, etc.
print(data["class_name"])  # "AppConfig"
print(data["fields"][0]["env_var"])  # "DATABASE_URL"
```

**HTML** - Styled output for web documentation:

```python
# Generate HTML with styled tables
html_docs = AppConfig.describe(output_format="html")

# Save to file
with open("config.html", "w") as f:
    f.write(html_docs)
```

**Dotenv Format** - For generating `.env.example` files:

```python
# Generate .env.example format
dotenv_docs = AppConfig.describe(output_format="dotenv")
print(dotenv_docs)
```

### Nested Configurations

Nested `DotEnvConfig` fields are expanded by default: each nested leaf gets its own row, the env var is computed with the nested class's own `env_prefix`, and the JSON `field_name` carries the dotted path. The nested field itself is not emitted as a row.

```python
class OIDCSettings(DotEnvConfig):
    env_prefix = "WARDEN_OIDC_"
    issuer: str = Field(default="")


class Settings(DotEnvConfig):
    env_prefix = "WARDEN_"
    oidc: OIDCSettings = Field(default_factory=OIDCSettings)


print(Settings.describe(output_format="dotenv"))
# # Configuration for Settings
# # All variables prefixed with: WARDEN_
#
# # Type: str
# # WARDEN_OIDC_ISSUER=""
```

Pass `recursive=False` to `describe()` or `generate_env_example()` for the shallow, one-row-per-top-level-field output. In that mode a nested section is rendered as one opaque, non-loadable placeholder row (e.g. `# WARDEN_OIDC=OIDCSettings(...)` showing the section's repr) rather than as settable environment variables — only the recursive output's leaf env vars load back.

### Markdown Heading and Section Controls

Markdown output defaults to a level-2 root heading. `heading_level` (1–6) lets the generated table sit correctly inside a larger documentation page, and `group_by_section=True` gives each nested config section its own subheading and table. `include_validators=False` drops `validator=<name>` entries while keeping every other constraint.

```python
Settings.describe(
    output_format="markdown",
    heading_level=3,
    group_by_section=True,  # `#### Section: oidc` and its own table
    include_validators=False,
)
```

Section subheadings render one level below the root, so `heading_level=6` with `group_by_section=True` raises `ValueError`; a non-`int` `heading_level` or one outside 1–6 is rejected too. `group_by_section` is supported for `markdown` and `dotenv` output only, and raises `ValueError` for `table`, `html`, or `json` rather than silently rendering an ungrouped table. The same keywords are accepted by `describe_configs()`.

### Truncating Values

Long values, descriptions, and constraints are truncated in the `table` and `markdown` formats by default; `json`, `dotenv`, and `html` render them in full. The `truncate` keyword overrides this per call:

```python
AppConfig.describe(truncate=True)  # force truncation in every format
AppConfig.describe(truncate=False)  # full values in every format, including table widths
```

### File Export

Save documentation directly to files using the `output` parameter:

```python
# Save as markdown
AppConfig.describe(output_format="markdown", output="docs/config.md")

# Save as HTML
AppConfig.describe(output_format="html", output="docs/config.html")

# Save as JSON
AppConfig.describe(output_format="json", output="config-schema.json")
```

### Generate `.env.example` Files

Automatically generate `.env.example` files for onboarding new developers:

```python
from dotenvmodel import DotEnvConfig, Field, SecretStr


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"

    api_key: str = Field(min_length=32, max_length=64, description="API key for external service")
    port: int = Field(default=8000, ge=1, le=65535, description="Server port number")
    database_password: SecretStr = Field(
        default=SecretStr("change_me_in_production"),
        min_length=8,
        description="Database connection password",
    )
    allowed_hosts: list[str] = Field(
        default_factory=list,
        separator=";",
        max_items=10,
        description="Allowed hostnames for CORS",
    )


# Generate and print .env.example
print(AppConfig.generate_env_example())

# Or save directly to file
AppConfig.generate_env_example(output=".env.example")
```

Output in `.env.example`:

```bash
# Configuration for AppConfig
# All variables prefixed with: APP_

# API key for external service
# Type: str | Constraints: min_length=32, max_length=64
# Example: APP_API_KEY=your_value_here
APP_API_KEY=

# Server port number
# Type: int | Constraints: ge=1, le=65535
# APP_PORT=8000

# Database connection password
# Type: SecretStr | Constraints: min_length=8
# APP_DATABASE_PASSWORD=your_secret_here

# Allowed hostnames for CORS
# Type: list[str] | Constraints: max_items=10, separator=';'
# Example: APP_ALLOWED_HOSTS=value1;value2;value3
# APP_ALLOWED_HOSTS=
```

The `.env.example` file includes:

- **Type information** - Shows the expected Python type
- **Parsing hints** - Explains how to format complex types (e.g., "comma-separated values" for lists)
- **Constraints** - Documents validation rules (min/max length, numeric ranges, etc.)
- **Examples** - Shows an author-declared `Field(example=...)` for any field, and generic type-based examples for required fields and empty collection defaults (a field with a real default shows it on its own commented line instead)
- **Commented defaults** - Optional fields are commented out with their default values
- **Secret handling** - SecretStr fields are masked appropriately

`generate_env_example()` also accepts `line_ending`, `comment_required` (write required value lines as `# VAR=`), `include_header` (omit the `# Configuration for ...` banner), `include_descriptions` (omit field description comments), `include_examples` (omit `# Example:` hint lines while keeping a sensitive field's masked placeholder value line), `include_validators` (hide `validator=<name>` from the constraints comment), and `group_by_section` (emit a `# Section: <dotted>` banner before each nested section).

Pass a list of config classes to render one combined `.env.example`; every entry is validated before rendering or file I/O, blocks appear in order separated by one blank line, and an empty list returns `""`:

```python
from dotenvmodel import generate_env_example

generate_env_example([AppConfig, DatabaseConfig], output=".env.example", comment_required=True)
```

`AppConfig.generate_env_example()` keeps its single-class form and, with default formatting controls, matches `AppConfig.describe(output_format="dotenv")` whenever the class declares each primary variable once and no fallback-alias coupling annotations apply (duplicate primary declarations are merged and primary keys that double as another field's fallback alias receive a coupling note in the template, while `describe()` stays lossless and documents every declaration without reconciliation notes); shared options such as `recursive`, `line_ending`, `include_validators`, and `group_by_section` produce identical output. The generate entry point additionally accepts `include_descriptions` and `include_examples`.

A primary environment variable declared in several places — two roots nesting the same section, two services that both declare `DATABASE_URL`, or two fields of one flattened config with colliding names — is written exactly once, at its first occurrence, so copying the template to `.env` produces no duplicate keys and a `default_factory` reached through the same shared or inherited declaration runs once. Compatible declarations merge: any `Field(sensitive=True)` declaration (including one inherited from an enclosing sensitive section) masks the retained entry's default, choices, and `Enum`/`Literal` members; any required declaration makes the entry a required `VAR=` line presented from that declaration's type; and an `# Also used by: OtherConfig` comment names every other consumer that declares it — the config root when that declaration sits in another root's block, including a root deduplication pruned entirely, the nested section class when another section shares the same block, or `ClassName.field_name` when a distinct second field on the same class resolves to the same variable (a later declaration that forced requiredness shows as `Other (required)`). A name that is another entry's fallback alias stays a separate primary entry annotated with the primary it belongs to. Declarations that disagree on type, constraints, separator, fallback aliases, or a comparable non-secret default raise `ValueError` naming only the variable, the declaring classes or fields, and the differing dimensions, before any file is written. `describe_configs(..., output_format="dotenv")` stays lossless and documents every declaration.

### Document Multiple Configurations

Use `describe_configs()` to document multiple related configuration classes:

```python
from dotenvmodel import DotEnvConfig, Field, describe_configs


class DatabaseConfig(DotEnvConfig):
    env_prefix = "DB_"
    host: str = Field(description="Database host")
    port: int = Field(default=5432, description="Database port")


class RedisConfig(DotEnvConfig):
    env_prefix = "REDIS_"
    host: str = Field(description="Redis host")
    port: int = Field(default=6379, description="Redis port")


# Generate documentation for all configs
all_docs = describe_configs([DatabaseConfig, RedisConfig], output_format="markdown")
print(all_docs)
```

Every entry is validated before any rendering or file I/O: a non-class entry, a bare `DotEnvConfig`, or a non-sequence argument raises `TypeError` naming only the offending type. An unknown `output_format` raises `ValueError` before any schema walk, `default_factory` call, or output write, and when validation passes and the sequence is empty, `describe_configs()` returns the `"No configuration classes provided."` placeholder.

### Practical Use Cases

**1. Generate `.env.example` files for onboarding:**

```python
# Generate .env.example with helpful comments and type information
AppConfig.generate_env_example(output=".env.example")

# Or combine every configuration root into one template
from dotenvmodel import generate_env_example

generate_env_example([AppConfig, DatabaseConfig, RedisConfig], output=".env.example")
```

**2. CI Configuration Validation:**

```python
import json
import os

# Get required environment variables from config schema
spec = json.loads(AppConfig.describe(output_format="json"))
required_vars = [f["env_var"] for f in spec["fields"] if f["required"]]

# Validate all required vars are set
missing = [var for var in required_vars if var not in os.environ]
if missing:
    print(f"ERROR: Missing required environment variables: {', '.join(missing)}")
    exit(1)
```

**3. Developer Onboarding:**

```python
import os

# Display configuration reference in development mode
if os.getenv("ENV") == "dev":
    print("\n" + "=" * 80)
    print("CONFIGURATION REFERENCE")
    print("=" * 80)
    print(AppConfig.describe())
    print("=" * 80 + "\n")
```

**4. Generate Documentation Website:**

```python
from dotenvmodel import describe_configs

# Generate markdown docs for all config classes
configs = [AppConfig, DatabaseConfig, RedisConfig, CacheConfig]

# Save as markdown
describe_configs(configs, output_format="markdown", output="docs/configuration.md")

# Or generate HTML version with styling
describe_configs(configs, output_format="html", output="docs/configuration.html")
```

**5. Build Tool Integration:**

```python
# build_docs.py - Run during build process
from your_app.config import AppConfig, DatabaseConfig

# Generate .env.example for repository
AppConfig.generate_env_example(output=".env.example")

# Generate markdown docs
AppConfig.describe(output_format="markdown", output="docs/CONFIG.md")

# Generate HTML for internal wiki
AppConfig.describe(output_format="html", output="docs/config.html")

print("✓ Configuration documentation generated")
```

## Environment Variable Prefixes

Use class-level prefixes to namespace environment variables:

```python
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

`DotEnvConfig`'s class-level settings (`env_prefix`, `strip_strings`, `url_unquote_secrets`, `interpolate_values`, `allow_non_finite`, `env_selector_var`, `extra_policy`, `extra_policy_scope`, `extra_ignored_vars`, `extra_ignored_prefixes`, and `cached_ttl`) are declared as `ClassVar[...]`. Override one with an unannotated assignment (as above) or a matching `ClassVar[...]` annotation. The instance-attribute spelling (`env_prefix: str = "DB_"`) still loads at runtime, but static type checkers reject it as an instance variable overriding a class variable. See [Overriding the Built-in Class-Level Knobs](docs/guides/fields.md#overriding-the-built-in-class-level-knobs).

### Prefix Behavior

- **Automatic Uppercasing**: Field names are automatically uppercased and prefixed
  - `host` → `DB_HOST`
  - `port` → `DB_PORT`

- **Aliases Override Prefix**: When using `alias`, the prefix is NOT applied (aliases are absolute)

  ```python
  class Config(DotEnvConfig):
      env_prefix = "APP_"
      db_url: str = Field(alias="DATABASE_URL")  # Reads DATABASE_URL (no prefix)
      api_key: str = Field()  # Reads APP_API_KEY (with prefix)
  ```

  Pass an ordered list to rename a variable without downtime: the first
  present alias wins, and layer priority is settled before alias order.

  ```python
  api_key: str = Field(alias=["NEW_API_KEY", "OLD_API_KEY"])
  ```

- **No Prefix by Default**: If `env_prefix` is not set, no prefix is applied

  ```python
  class Config(DotEnvConfig):
      # No env_prefix defined
      host: str = Field()  # Reads HOST
  ```

### Strict Unknown-Key Handling

Set `extra_policy` to have the load check its selected candidate keys against the declared field inputs:

```python
class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"  # or "warn"; the default "ignore" does not scan

    port: int = Field(default=8000)


# APP_PROT (a typo) is in the APP_ scope but no field reads it
try:
    AppConfig.load()
except UnknownFieldError as e:
    print(e.env_var_name)  # APP_PROT
```

- `"ignore"` (default) performs no scan at all — zero overhead.
- `"warn"` logs one sorted, values-free warning per load naming every unknown variable, with close declared spellings inline.
- `"forbid"` raises one `UnknownFieldError` per unknown variable, aggregated with field errors in `MultipleValidationErrors`, each carrying the close declared spellings in `suggestions`.

The root class's policy governs its whole nested tree, and the root class's `env_selector_var` is never reported. A strict policy needs prefix scope when the scan includes the process environment (the default `extra_policy_scope = "all"`): either a non-empty root `env_prefix`, or an empty-prefix root container with at least one prefixed child section, where every leaf sits under a prefixed child section or declares a non-empty alias — so unrelated ambient variables cannot be mistaken for config. `load_from_dict(validate=False)` performs no unknown-key enforcement. See [Environment Prefixes](docs/guides/prefixes.md#strict-unknown-key-handling) for the full rules.

`extra_policy_scope` decides which sources the scan checks. The default `"all"` checks the process environment (when read) and the `.env` files. Set it to `"dotenv"` to check only the `.env` files and the keys of a `load_from_dict()` dict, which lets an unprefixed config keep `read_environ=True` and enforce a strict policy on its own dotfiles:

```python
class AppConfig(DotEnvConfig):
    extra_policy = "forbid"
    extra_policy_scope = "dotenv"  # check .env* only; still read os.environ values

    port: int = Field(default=8000)
```

Process environment values, `override`, `${VAR}` interpolation, and `field_sources` provenance are unaffected — only the checked candidate set narrows. The root class's setting governs its load, a nested section's own value is inert until that section is loaded directly, and `find_unknown_env_vars()` / `inspect_env_vars()` use their own `read_environ` / `read_dotfiles` arguments instead. An invalid value fails at class-definition time.

When the prefix is shared with variables the model does not own — an orchestration flag, a runtime toggle, a `${VAR}` interpolation helper — exempt their exact names instead of disabling the policy (matching is exact and case-sensitive, so genuine typos still raise):

```python
class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"
    extra_ignored_vars = frozenset({"APP_LEGACY_FLAG", "APP_BASE_URL"})

    port: int = Field(default=8000)
    url: str = Field(default="${APP_BASE_URL}/api")
```

A nested config's `extra_ignored_vars` joins the root load's recognised names, subclasses inherit it through normal class override rules, and an invalid declaration (a non-`frozenset`, a non-`str` entry, or a blank entry) fails at class-definition time. The setting never appears in `get_fields()`, `describe()`, or `generate_env_example()`.

When a whole namespace belongs to another subsystem — an SDK's `APP_OTEL_*`, a feature-flag service's `APP_FEATURE_*` — exempt the prefix instead of listing every variable:

```python
class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"
    extra_ignored_prefixes = frozenset({"APP_OTEL_", "APP_FEATURE_"})

    port: int = Field(default=8000)
```

`extra_ignored_prefixes` follows the same inheritance, nesting, validation, and display rules as `extra_ignored_vars`, and matching is a literal, case-sensitive prefix test. An entry only exempts a variable when it is at least as long as the most specific `env_prefix` that variable also matches, so a broad `"APP_"` never hides a typo inside a more-specific `APP_DB_` section while `"APP_OTEL_"` still covers its own namespace. It only narrows the scan: it never supplies the prefix scope a strict policy requires.

### Multiple Config Classes with Different Prefixes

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

#### Checking All Configs Before Loading

With overlapping prefix scopes, loading one config with `extra_policy="forbid"` can report a sibling's variables as unknown. Check the whole set at once instead:

```python
from dotenvmodel import find_unknown_env_vars

for unknown in find_unknown_env_vars([AppConfig, DatabaseConfig, RedisConfig], env="prod"):
    print(unknown.name, unknown.sources, unknown.suggestions)
    # DB_PROT ('dotenv',) ('DB_PORT',)
```

Recognition is exactly `extra_policy`'s — declared field names and aliases, nested sections, root selector variables, `extra_ignored_vars`, and `extra_ignored_prefixes` — applied to the union of the given classes. Reports are sorted by name and name their source(s); scanned values are never returned or expanded. Pass `environ=` to replace `os.environ`, `dotenv_layer=` to replace the dotfile cascade, or a resolved `LoadParams` record as `params=` such as `config.loaded_with()` to reuse an earlier call's settings without resolving the ambient `ENV` / `DOTENV_*` knobs again; `read_dotfiles=False` and `read_environ=False` skip a source. Invalid arguments fail before any dotfile is read. Use `inspect_env_vars()` when you also want the recognized and ignored names; pass `include_ignored_in_suggestions=True` to either function to let a typo suggest an exact `extra_ignored_vars` entry. See [Diagnostics](docs/api-reference/diagnostics.md).

### Nested Configuration

A field typed as another `DotEnvConfig` subclass is loaded as a nested config, resolving its own fields (including defaults) from its own `env_prefix` — independently of the parent's prefix:

```python
class OIDCSettings(DotEnvConfig):
    env_prefix = "WARDEN_OIDC_"
    issuer: str = Field(default="")
    session_max_age_seconds: int = Field(default=28800)


class Settings(DotEnvConfig):
    env_prefix = "WARDEN_"
    service_name: str = Field(default="warden")
    oidc: OIDCSettings = Field(default_factory=OIDCSettings)


settings = Settings.load_from_dict(
    {
        "WARDEN_OIDC_SESSION_MAX_AGE_SECONDS": "3600",
    }
)
settings.oidc.session_max_age_seconds  # 3600 (overridden)
settings.oidc.issuer  # "" (nested default, not the parent's prefix)
```

Nested `env_prefix` values are **absolute, not concatenated** with the parent's — `OIDCSettings.env_prefix` above is `WARDEN_OIDC_` in full, not appended to `Settings.env_prefix`. `.load()`, `.load_from_dict()`, and `.reload()` all resolve nested fields the same way. `describe()` and `generate_env_example()` recurse into nested sections and emit each leaf's real env var (see [Nested Configurations](#nested-configurations)).

The class-level processing and validation policies — `strip_strings`, `url_unquote_secrets`, `interpolate_values`, and `allow_non_finite` — are inherited downwards: a nested section takes the enclosing section's value for each one unless the nested class (or a base or mixin it inherits from) declares its own, and a per-field pin still wins over both. See [Upgrading to 1.7](#upgrading-to-17) for how nested-section inheritance of the original three settings changed.

#### Conditional Sections

An optional nested section (`NestedConfig | None` / `Optional[NestedConfig]`) is loaded only when at least one of its own leaf variables has a usable value:

```python
class FeatureFlags(DotEnvConfig):
    env_prefix = "WARDEN_FLAGS_"
    new_checkout: bool = Field(default=False)
    rollout_percent: int = Field(default=0, ge=0, le=100)


class Settings(DotEnvConfig):
    env_prefix = "WARDEN_"
    service_name: str = Field(default="warden")
    flags: FeatureFlags | None = Field(default=None)


Settings.load_from_dict({}).flags  # None — nothing to load
Settings.load_from_dict({"WARDEN_FLAGS_ROLLOUT_PERCENT": "10"}).flags.rollout_percent  # 10
```

- **Activation is value-based, not presence-based.** A missing leaf value, an explicit empty value (`WARDEN_FLAGS_ROLLOUT_PERCENT=`), or a whitespace-only value for a type where whitespace means unset (`int`, `bool`, `Literal`, …) all leave the section off, so a template that emits optional keys as empty does not switch it on.
- **The usual precedence decides.** Each leaf's winning value comes from the same process-environment / `.env` rule as any other field, so `os.environ["WARDEN_FLAGS_ROLLOUT_PERCENT"]=""` suppresses a `.env` value and keeps the section off under `override=False`.
- **An inactive section is `None`**, or the field's declared `default` / `default_factory`. A `default_factory` that only constructs the section is hydrated through a normal empty load, so its own field defaults are populated rather than leaking an all-`None` instance.
- **An active section is a real load**: required leaves, constraints, validators, inherited policies, and `post_load()` all run exactly as for a plain nested section, and `reload()` switches cleanly between `None` and a loaded section as the environment changes.
- **`Required` means “must be populated”**: an optional nested field declared with the `Required` sentinel raises `MissingFieldError` when no leaf has a value.
- **Everything schema-aware follows the same tree**: `describe()`, `generate_env_example()`, `iter_fields()`, `env_var_names()`, `env_prefixes()`, `iter_sensitive_values()`, `extra_policy`, and `find_unknown_env_vars()` / `inspect_env_vars()` treat the optional section's leaves as real fields. In `describe()`/`iter_fields()` those leaves are never reported as required, because the section itself may be absent.

A union that mixes a nested section with any other non-`None` type (for example `OIDCSettings | dict`) is not a loadable nested field and is rejected with a `TypeError` naming the supported spellings.

## Error Handling

### Missing Required Field

```python
class AppConfig(DotEnvConfig):
    api_key: str = Field()


try:
    config = AppConfig.load()
except MissingFieldError as e:
    print(e)
    # MissingFieldError: Required field 'api_key' is not set.
    #
    # Environment variable name: API_KEY
    # Field type: str
    # Hint: Set API_KEY in your environment or .env file
```

### Type Coercion Error

```python
class AppConfig(DotEnvConfig):
    port: int = Field(default=8000)


try:
    config = AppConfig.load_from_dict({"PORT": "abc"})
except TypeCoercionError as e:
    print(e)
    # TypeCoercionError: Failed to coerce field 'port' to type int.
    #
    # Value: 'abc'
    # Environment variable: PORT
    # Error: invalid literal for int() with base 10: 'abc'
    # Hint: Ensure PORT contains a valid int
```

### Validation Constraint Error

```python
class AppConfig(DotEnvConfig):
    port: int = Field(default=8000, ge=1, le=65535)


try:
    config = AppConfig.load_from_dict({"PORT": "99999"})
except ConstraintViolationError as e:
    print(e)
    # ConstraintViolationError: Field 'port' violates constraint.
    #
    # Value: 99999
    # Constraint: le=65535
    # Error: Value must be less than or equal to 65535
    # Hint: Set PORT to a value that satisfies the constraint
```

### Unknown Environment Variable

Raised by `extra_policy = "forbid"` when a variable selected for the load's unknown-key scan matches neither a field nor an `extra_ignored_vars` entry or `extra_ignored_prefixes` prefix. The message and the error carry the key name and, when the key resembles a declared name, the closest spellings, never the variable's value:

```python
class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy = "forbid"
    port: int = Field(default=8000)


try:
    config = AppConfig.load_from_dict({"APP_PROT": "9000"})
except UnknownFieldError as e:
    print(e)
    # UnknownFieldError: Unknown environment variable 'APP_PROT'.
    #
    # Environment variable: APP_PROT
    # Did you mean: APP_PORT?
    # Hint: Remove it, add a matching field, list it in extra_ignored_vars or extra_ignored_prefixes, or set extra_policy='ignore' to allow variables that no field reads
```

## Advanced Examples

### Complete Application Configuration

```python
from pathlib import Path
from dotenvmodel import DotEnvConfig, Field, Required


class DatabaseConfig(DotEnvConfig):
    env_prefix = "DB_"  # Namespace with DB_ prefix
    host: str = Field()
    port: int = Field(default=5432)
    name: str = Field()
    pool_size: int = Field(default=10, ge=1, le=100)
    pool_timeout: float = Field(default=30.0, gt=0)
    echo: bool = Field(default=False)


class RedisConfig(DotEnvConfig):
    env_prefix = "REDIS_"  # Namespace with REDIS_ prefix
    host: str = Field()
    port: int = Field(default=6379)
    password: str | None = Field(default=None)
    db: int = Field(default=0, ge=0, le=15)
    socket_keepalive: bool = Field(default=True)


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"  # Namespace with APP_ prefix

    # App settings
    environment: str = Field(default="dev", choices=["dev", "test", "staging", "prod"])
    debug: bool = Field(default=False)
    secret_key: str = Field(min_length=32)

    # Server settings
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=8000, ge=1, le=65535)
    workers: int = Field(default=4, ge=1)

    # External services (using alias to override prefix)
    api_base_url: str = Field(alias="API_BASE_URL")
    api_timeout: float = Field(default=30.0, ge=0.1, le=300.0)

    # Feature flags
    enable_caching: bool = Field(default=True)
    enable_metrics: bool = Field(default=False)

    # Lists and paths
    allowed_origins: list[str] = Field(default_factory=list)
    upload_dir: Path = Field(default=Path("/tmp/uploads"))


# Load all configs with prefixes
# DatabaseConfig reads: DB_HOST, DB_PORT, DB_NAME, etc.
# RedisConfig reads: REDIS_HOST, REDIS_PORT, REDIS_PASSWORD, etc.
# AppConfig reads: APP_ENVIRONMENT, APP_DEBUG, APP_HOST, API_BASE_URL (alias), etc.
db_config = DatabaseConfig.load(env="prod")
redis_config = RedisConfig.load(env="prod")
app_config = AppConfig.load(env="prod")

# Reload configuration when environment changes
# (e.g., after receiving SIGHUP signal or config update)
db_config.reload()  # Reloads with same env="prod"
redis_config.reload()
app_config.reload()
```

### Testing Configuration

Configuration tests should be hermetic — fixed inputs, no reliance on the developer's shell or a repository `.env` file. The [Testing guide](docs/guides/testing.md) covers the full set of seams; the patterns below are the short version.

```python
import pytest
from dotenvmodel import DotEnvConfig, Field, Required, MissingFieldError


class TestConfig(DotEnvConfig):
    database_url: str = Required
    api_key: str = Required
    port: int = Field(default=8000)
    debug: bool = Field(default=False)


def test_load_from_dict():
    config = TestConfig.load_from_dict(
        {
            "database_url": "sqlite:///:memory:",
            "api_key": "test-key-123",
            "debug": "true",
        }
    )

    assert config.database_url == "sqlite:///:memory:"
    assert config.api_key == "test-key-123"
    assert config.debug is True


def test_missing_required_field():
    with pytest.raises(MissingFieldError) as exc_info:
        TestConfig.load_from_dict({"api_key": "test"})

    assert "database_url" in str(exc_info.value)


@pytest.fixture
def test_config():
    """Fixture providing test configuration."""
    return TestConfig.load_from_dict(
        {
            "database_url": "sqlite:///:memory:",
            "api_key": "test-key",
        }
    )


def test_with_fixture(test_config):
    assert test_config.database_url == "sqlite:///:memory:"
```

The `load_from_dict()` examples above test a config's field-parsing logic directly. If the config class your application uses exposes the process-wide `cached()` singleton, one test's cached instance will leak into the next. Use `cached_override()` for a scoped, self-restoring per-test override (the recommended approach, structurally similar to Django's `override_settings`):

```python
def test_with_custom_config():
    test_config = TestConfig.load_from_dict(
        {"database_url": "postgresql://localhost/test", "api_key": "test-key-123"}
    )
    with TestConfig.cached_override(test_config):
        assert TestConfig.cached() is test_config
    # Previous cached() state is automatically restored here, even if the test raised.
```

For a blanket teardown between test modules, use `reset_cached()` in an `autouse` fixture:

```python
@pytest.fixture(autouse=True)
def reset_config_cache():
    yield
    TestConfig.reset_cached()
```

See the [Caching guide](docs/guides/loading.md#caching-a-singleton-instance) for the full lazy/thread-safe singleton pattern, test idioms, and guidance on when `cached()` is appropriate vs. dependency injection. Use `is_cached()` / `peek_cached()` when a test or pre-startup check needs to inspect the cache without triggering `load()`. A long-running service that must pick up rotated values on its own can set the class-level `cached_ttl` (a `timedelta` or a positive number of seconds) so an expired instance is refreshed by the next `cached()` call — see [Expiring the cache](docs/guides/loading.md#expiring-the-cache).

When a test must exercise the real cascade, and an ambient config variable or a previously cached instance would make it flaky, wrap it in `isolated_env()`. It scrubs the six load knobs, the config's own env vars and prefixes, pins the dotfile knobs per call (`read_dotfiles`, `load_local`, and `env_dir`; passing `None` for `load_local` leaves that knob absent so `load()`'s own default applies), clears the config tree's caches, applies any explicit `env={...}` overrides last (so knob keys in `env` override every argument pin, and passing `os.environ` or an ambient copy reinstates scrubbed variables and knobs), and restores the exact prior environment and cache state on exit, even when the test fails:

```python
from dotenvmodel.testing import isolated_env


def test_dotenv_cascade(tmp_path):
    (tmp_path / ".env").write_text(
        "DATABASE_URL=postgresql://localhost/test\nAPI_KEY=test-key-123\nPORT=9000\n"
    )

    with isolated_env(TestConfig, read_dotfiles=True, env_dir=tmp_path):
        assert TestConfig.load().port == 9000
```

See the [Testing guide](docs/guides/testing.md#isolating-the-process-environment-and-caches) for the full isolation contract.

## Best Practices

1. **Use Type Hints**: Always specify type hints for proper validation
   ```python
   port: int = Field(default=8000)  # ✓ Good
   port = Field(default=8000)  # ✗ Bad - no type hint
   ```

2. **Use Validation**: Add constraints to catch configuration errors early
   ```python
   port: int = Field(default=8000, ge=1, le=65535)
   ```

3. **Use Aliases**: Keep environment variable names consistent with conventions
   ```python
   postgres_dsn: str = Field(alias="DATABASE_URL")
   ```

4. **Prefer Default Factories for Mutable Defaults**: Literal mutable defaults are safe (each `load()` deep-copies them), but a factory skips that per-load copy cost
   ```python
   hosts: list[str] = Field(default_factory=list)  # ✓ Best - fresh list per load
   hosts: list[str] = Field(default=["localhost"])  # ✓ Safe - deep-copied per load
   ```

5. **Document Fields**: Use descriptions for complex configurations
   ```python
   timeout: float = Field(default=30.0, ge=0.1, description="API request timeout in seconds")
   ```

## Requirements

- Python 3.12+
- python-dotenv
- typing-extensions

## Upgrading to 1.7

### Nested Section Policy Inheritance

Starting in 1.7, nested `DotEnvConfig` sections inherit their enclosing class's processing policies — `strip_strings`, `url_unquote_secrets`, and `interpolate_values` — unless overridden on the nested class (or an intermediate base/mixin) or per field. Previously, nested sections always evaluated those three settings against `DotEnvConfig`'s own defaults (`strip_strings = False`, `url_unquote_secrets = True`, `interpolate_values = True`), ignoring the parent class.

Review nested configs whose enclosing class sets any non-default policy, because loaded values can change without raising an error:

- **`strip_strings = True` on an enclosing class** now strips string-like fields in nested sections too.
- **`url_unquote_secrets = False` on an enclosing class** now keeps percent-encoded `SecretStr` values raw in nested sections too.
- **`interpolate_values = False` on an enclosing class** now disables `${VAR}` interpolation in dotfile values and literal string defaults in nested sections too.

To preserve the previous standalone behavior for a nested section or specific field, opt out explicitly:

```python
class LegacyNestedSection(DotEnvConfig):
    env_prefix = "LEGACY_"

    # Restore standalone defaults for the whole nested section:
    strip_strings = False
    url_unquote_secrets = True
    interpolate_values = True

    token: SecretStr = Field()
    raw_value: str = Field()


class SelectiveNestedSection(DotEnvConfig):
    env_prefix = "NESTED_"

    # Or opt out per field while inheriting the rest:
    raw_value: str = Field(strip=False)
    encoded_secret: SecretStr = Field(url_unquote=True)
    templated: str = Field(default="${BASE}/v1", interpolate=True)
```

## Known Limitations

### Thread Safety

`DotEnvConfig` instances are **not thread-safe** during `reload()`. If multiple threads call `reload()` on the same instance concurrently, field values may become inconsistent. In multi-threaded server environments (FastAPI, gunicorn, etc.):

- Call `load()` once at startup and share the immutable instance, or use `cached()` for a built-in lazy, thread-safe singleton that does this automatically
- If you need to reload, use a lock or create a new instance via `load()` instead of calling `reload()` on a shared instance
- Avoid calling `reload()` while request handlers are reading config values
- In tests that need different configurations per test, use `cached_override()` for a scoped, self-restoring override, or `reset_cached()` in a fixture for a blanket teardown between test modules

### Union Types

Unions that pair `Literal` sentinels with one scalar type are supported: `int | Literal["auto"]`, `timedelta | Literal["never"] | None`, and split arms such as `Literal["a"] | Literal["b"] | int`. The scalar arm may be `int`, `float`, `Decimal`, `bool`, `date`, `datetime`, `timedelta`, `UUID`, or a non-sensitive `Enum` subclass. See [Disjoint Literal Unions](docs/guides/types.md#disjoint-literal-unions).

```python
class Config(DotEnvConfig):
    workers: int | Literal["auto"] = Field(default="auto", ge=1)
    timeout: timedelta | Literal["never"] | None = Field(default=None)
```

Other multi-scalar unions remain unsupported. Types like `str | int` or `Union[str, int]`, and unions of two non-`Literal` scalars such as `int | float`, are not currently supported. A non-optional union must contain only `Literal` arms or pair those sentinels with exactly one supported scalar.

**Workaround**: Use a single type (typically `str`) and handle conversion in your application code:

```python
class Config(DotEnvConfig):
    value: str = Field()


config = Config.load()
# Convert to int if needed in your code
value_as_int = int(config.value) if config.value.isdigit() else config.value
```

A nested `DotEnvConfig` section follows the same rule: it must be declared as `Section` or `Optional[Section]`. Combining it with another type (for example `Section | dict`) is rejected with a `TypeError` at load and schema-walk time rather than silently resolving the field's default.

### Strict `extra_policy` and Interpolation Helpers

A variable used only as a `${VAR}` interpolation reference inside a checked prefix is not a declared field input, so a strict `extra_policy` (`warn`/`forbid`) reports it as unknown. List the helper's exact name in the class-level `extra_ignored_vars`, keep it outside the checked prefixes, or declare a matching field — see [Strict Unknown-Key Handling](docs/guides/prefixes.md#strict-unknown-key-handling) and [Exempting Known Variables](docs/guides/prefixes.md#exempting-known-variables). For the same reason, an `ENV=...` entry inside a dotfile in an unprefixed dotfile-only strict load is reported as unknown: the environment selector resolves from `os.environ` and is never read from dotfiles.

## License

MIT License - see [LICENSE](LICENSE) for details.

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request.

## Links

- [GitHub Repository](https://github.com/AZX-PBC-OSS/dotenvmodel)
