# Supported Types

dotenvmodel supports a wide range of Python types with automatic coercion from environment variable strings. This page covers every supported type with code examples and the expected environment variable format.

For the complete API reference, see [Types API](../api-reference/types.md).

---

## Basic Types

=== "String"

    ```python
    class Config(DotEnvConfig):
        name: str = Field()
    ```

    ```bash
    # .env
    NAME=myapp
    ```

    ```python
    config = Config.load()
    assert config.name == "myapp"
    ```

=== "Integer"

    ```python
    class Config(DotEnvConfig):
        port: int = Field(default=8000)
    ```

    ```bash
    # .env
    PORT=3000
    ```

    ```python
    config = Config.load()
    assert config.port == 3000  # int
    ```

=== "Float"

    ```python
    class Config(DotEnvConfig):
        timeout: float = Field(default=30.0)
    ```

    ```bash
    # .env
    TIMEOUT=60.5
    ```

    ```python
    config = Config.load()
    assert config.timeout == 60.5  # float
    ```

=== "Boolean"

    Booleans accept multiple string formats (case-insensitive):

    - **True:** `"true"`, `"1"`, `"yes"`, `"on"`, `"t"`, `"y"`
    - **False:** `"false"`, `"0"`, `"no"`, `"off"`, `"f"`, `"n"`

    An empty value (`DEBUG=`) is unset rather than false: a required `bool` raises `MissingFieldError`, and a `bool` with a default keeps that default. A whitespace-only value (`DEBUG="   "`) is unset too, independently of `strip_strings`.

    ```python
    class Config(DotEnvConfig):
        debug: bool = Field(default=False)
    ```

    ```bash
    # .env
    DEBUG=true
    ```

    ```python
    config = Config.load()
    assert config.debug is True
    ```

=== "Path"

    `Path` fields are resolved by default (`expanduser` + `resolve`). Use `resolve_path=False` to keep raw paths.

    ```python
    from pathlib import Path


    class Config(DotEnvConfig):
        config_path: Path = Field(default=Path("/etc/app"))
        # Resolved: ~/logs -> /home/user/logs, ./output -> /cwd/output

        log_dir: Path = Field(resolve_path=False)  # raw, no resolution

        # The path must exist, and must be a regular file or a directory
        certificate: Path = Field(require_file=True)
        data_dir: Path = Field(require_dir=True)

        # A relative value resolves against the load's env_dir, not the cwd
        cache_dir: Path = Field(resolve_relative_to="env_dir")
    ```

    ```bash
    # .env
    CONFIG_PATH=/opt/myapp/config
    LOG_DIR=logs/raw
    CERTIFICATE=/etc/ssl/cert.pem  # an existing regular file
    DATA_DIR=/var/lib/app  # an existing directory
    CACHE_DIR=cache/models
    ```

    ```python
    config = Config.load(env_dir="/srv/app/config")
    assert config.config_path == Path("/opt/myapp/config").resolve()
    assert config.cache_dir == Path("/srv/app/config/cache/models").resolve()
    ```

    `resolve_relative_to="env_dir"` keeps a relative value meaningful when the
    process runs from a different working directory than the one the
    configuration was written for. Absolute paths and `~/` paths are unaffected,
    because both already name their own location. A load with no `env_dir`
    context, such as `load_from_dict()`, falls back to the working directory. On
    Windows, a value that is drive-relative (`C:folder`) or root-relative
    (`\folder`) is rejected, because its location depends on a current drive the
    base directory cannot supply.

    `require_file` and `require_dir` imply `require_exists`, accept symlinks that
    point at the required kind, and reject missing paths, the wrong kind, and
    broken symlinks. They apply per element in a collection too, and a typed
    `Path` default inside a collection is finalized on every load without
    mutating the declared default:

    ```python
    class Config(DotEnvConfig):
        certificates: list[Path] = Field(default_factory=list, require_file=True)
        mounts: dict[Path, Path] = Field(default={Path("~"): Path("~/data")})
    ```

    `describe()` and `generate_env_example()` name the non-default options in
    their constraints column, so generated documentation shows which paths are
    required and which are anchored to the load's `env_dir`. See
    [Configuration Documentation](configuration-docs.md#shared-variables-across-configurations).

---

## Collection Types

Collection types are parsed from comma-separated strings by default. Use the `separator` parameter to change the delimiter.

=== "List"

    ```python
    class Config(DotEnvConfig):
        # List of strings
        hosts: list[str] = Field(default_factory=list)

        # List of integers
        ports: list[int] = Field(default_factory=list)

        # Custom separator
        tags: list[str] = Field(default_factory=list, separator=";")
    ```

    ```bash
    # .env
    HOSTS=localhost,example.com,*.example.com
    PORTS=8000,8001,8002
    TAGS=web;api;backend
    ```

    ```python
    config = Config.load()
    assert config.hosts == ["localhost", "example.com", "*.example.com"]
    assert config.ports == [8000, 8001, 8002]
    assert config.tags == ["web", "api", "backend"]
    ```

=== "Set"

    Sets automatically deduplicate values.

    ```python
    class Config(DotEnvConfig):
        roles: set[str] = Field(default_factory=set)
    ```

    ```bash
    # .env
    ROLES=admin,user,admin
    ```

    ```python
    config = Config.load()
    assert config.roles == {"admin", "user"}
    ```

=== "Tuple"

    Tuples support variadic (`tuple[T, ...]`), fixed-length positional (`tuple[T1, T2, ...]`), and empty (`tuple[()]`) annotations:

    - **Variadic (`tuple[T, ...]`):** accepts any number of items (coerced to `T`); a blank value (`""`) becomes `()`.
    - **Fixed-length (`tuple[T1, T2, ...]`):** enforces the exact element count and coerces each position to its declared type. A wrong item count — including a blank value `""` — raises `TypeCoercionError` rather than collapsing to `()`.
    - **Empty (`tuple[()]`):** enforces zero elements — accepts only `""` (producing `()`) and rejects non-empty values.

    ```python
    class Config(DotEnvConfig):
        coordinates: tuple[str, ...] = Field()
        endpoint: tuple[str, int] = Field()
        empty_only: tuple[()] = Field(default=())
    ```

    ```bash
    # .env
    COORDINATES=x,y,z
    ENDPOINT=localhost,5432
    EMPTY_ONLY=
    ```

    ```python
    config = Config.load()
    assert config.coordinates == ("x", "y", "z")
    assert config.endpoint == ("localhost", 5432)
    assert config.empty_only == ()
    ```

=== "Dictionary"

    Dicts use `key=value` pairs separated by the `separator` (default comma).

    ```python
    class Config(DotEnvConfig):
        headers: dict[str, str] = Field(default_factory=dict)
    ```

    ```bash
    # .env
    HEADERS=Content-Type=application/json,Accept=*/*
    ```

    ```python
    config = Config.load()
    assert config.headers == {"Content-Type": "application/json", "Accept": "*/*"}
    ```

!!! tip "Custom separators"
    If your values contain commas, use a different delimiter: `separator=";"`, `separator="|"`, etc. Multi-character delimiters are supported. The separator applies to `list`, `set`, `tuple`, and `dict` types, and must be a non-empty string; an empty or non-string separator raises at declaration time.

### Dropping Empty Items

A leading, trailing, or repeated separator leaves a blank item. String
collections keep those blank items by default; set `drop_empty=True` to drop
them before they are coerced.

```python
class Config(DotEnvConfig):
    hosts: list[str] = Field(default_factory=list, drop_empty=True)
    roles: set[str] = Field(default_factory=set, drop_empty=True)
    coordinates: tuple[str, ...] = Field(default=(), drop_empty=True)
```

```bash
# .env
HOSTS=localhost,,example.com,
```

```python
config = Config.load()
assert config.hosts == ["localhost", "example.com"]
```

The option applies to `list[T]`, `set[T]`, `tuple[T, ...]`, the
unparameterized `typing.List`/`typing.Set`/`typing.Tuple` spellings, and their
`Optional` forms. Declaring it on any other annotation — a non-collection, a
fixed-length `tuple[T1, T2]`, `dict`, `Json[...]`, `frozenset`, or a nested
section — raises `TypeError` when the class is defined, or `TypeCoercionError`
at load time when a deferred PEP 695 alias resolves to one of those. A non-`bool`
argument (`0`, `1`, `"true"`) raises `TypeError`. Filtering runs on the stripped tokens before
element coercion, so `min_items`/`max_items` count the items actually kept,
`url_unquote` still decodes a value such as `%20` to a space, an element error
keeps its original position in the value, and typed defaults and typed overrides
are never filtered. A blank value still maps an `Optional` collection to `None`,
while a whitespace-only value filters down to an empty collection.

---

## Advanced Types

=== "UUID"

    ```python
    from uuid import UUID


    class Config(DotEnvConfig):
        tenant_id: UUID = Field()
    ```

    ```bash
    # .env
    TENANT_ID=550e8400-e29b-41d4-a716-446655440000
    ```

    ```python
    config = Config.load()
    assert config.tenant_id == UUID("550e8400-e29b-41d4-a716-446655440000")
    ```

    Use `uuid_version` to require a specific UUID version. See [Validation](validation.md#uuid-version).

=== "Decimal"

    Use `Decimal` for precise arithmetic (e.g., monetary values).

    ```python
    from decimal import Decimal


    class Config(DotEnvConfig):
        price: Decimal = Field()
        tax_rate: Decimal = Field(ge=Decimal("0"), le=Decimal("1"))
    ```

    ```bash
    # .env
    PRICE=19.99
    TAX_RATE=0.0825
    ```

    ```python
    config = Config.load()
    assert config.price == Decimal("19.99")
    ```

=== "Datetime"

    `datetime` fields use ISO 8601 format.

    ```python
    from datetime import datetime


    class Config(DotEnvConfig):
        created_at: datetime = Field()
    ```

    ```bash
    # .env
    CREATED_AT=2025-01-15T10:30:00
    ```

    ```python
    config = Config.load()
    assert config.created_at == datetime(2025, 1, 15, 10, 30, 0)
    ```

=== "Date"

    `date` fields accept an ISO 8601 calendar date (`YYYY-MM-DD`). A timestamp
    is not a calendar date and is rejected, so a `date` field can never
    silently drop its time component. Strip padding with `strip=True` or the
    class-level `strip_strings` when the source pads its values.

    ```python
    from datetime import date


    class Config(DotEnvConfig):
        released_on: date = Field()
    ```

    ```bash
    # .env
    RELEASED_ON=2025-01-15
    ```

    ```python
    config = Config.load()
    assert config.released_on == date(2025, 1, 15)
    ```

=== "Timedelta"

    `timedelta` accepts human-readable duration strings and ISO-8601 durations.

    **Supported units (case-insensitive):** `ms`, `s`, `m`, `h`, `d`, `w`

    **ISO-8601 designators (case-insensitive):** `W` (weeks), `D` (days), and `H`, `M`, `S` after `T`

    ```python
    from datetime import timedelta


    class Config(DotEnvConfig):
        cache_ttl: timedelta = Field()
    ```

    ```bash
    # .env — human-readable or ISO-8601, both produce timedelta(hours=1, minutes=30):
    CACHE_TTL=1h30m
    # or: CACHE_TTL=PT1H30M
    # or as plain seconds: CACHE_TTL=5400
    ```

    ```python
    config = Config.load()
    assert config.cache_ttl == timedelta(hours=1, minutes=30)
    ```

    !!! example "Duration formats"
        | Format | Meaning |
        |--------|---------|
        | `90` | 90 seconds |
        | `90s` | 90 seconds |
        | `1h30m` or `1h 30m` | 1 hour 30 minutes |
        | `2d` | 2 days |
        | `500ms` | 500 milliseconds |
        | `1w` | 1 week |
        | `1d2h30m` or `1d 2h 30m` | 1 day 2 hours 30 minutes |
        | `PT5S` | 5 seconds (ISO-8601) |
        | `PT24H` or `P1D` | 1 day (ISO-8601) |
        | `P2W` | 2 weeks (ISO-8601) |
        | `P1W2DT3H4M5S` | 1 week 2 days 3 hours 4 minutes 5 seconds (ISO-8601) |
        | `PT0.5S` or `PT0,5S` | half a second (ISO-8601, `.` or `,`) |
        | `-PT30M` | minus 30 minutes (ISO-8601, leading sign) |

    !!! note "The whole string must parse"
        Optional whitespace is allowed around the value and between `<amount><unit>` components, but trailing or embedded non-duration characters are rejected rather than ignored: `1hour` and `1h; rm -rf /` raise `TypeCoercionError` instead of silently becoming one hour. Out-of-range durations (e.g. `1e20` seconds) also raise `TypeCoercionError`.

    !!! warning "ISO-8601 durations"
        ISO-8601 durations must use the canonical order `P[n]W[n]D[T[n]H[n]M[n]S]` (combining weeks with days or time follows ISO 8601-2); a decimal `.` or `,` is allowed only on the final present component (`PT0.5S` and `P1DT2.5H` parse, `PT1.5H30M` does not). Empty designators (`P`, `PT`), a dangling `T`, scientific notation, internal whitespace, and non-ASCII digits raise `TypeCoercionError`.

        Calendar years (`P1Y`) and date-position months (`P1M`, before `T`) are rejected with an actionable message because a `timedelta` cannot represent them; use days or weeks (`P30D`, `P2W`) instead. `PT1M` after `T` is one minute and parses normally.

---

## Secret Types

### SecretStr

`SecretStr` hides sensitive values in logs and `repr` output. Use it for API keys, passwords, and tokens.

```python
from dotenvmodel import DotEnvConfig, Field
from dotenvmodel.types import SecretStr


class Config(DotEnvConfig):
    api_key: SecretStr = Field(min_length=32)
    password: SecretStr = Field()
```

```bash
# .env
API_KEY=super-secret-key-with-at-least-32-chars
PASSWORD=hunter2
```

```python
config = Config.load()
print(config.api_key)  # **********
print(repr(config.api_key))  # SecretStr('**********')
print(config.api_key.get_secret_value())  # 'super-secret-key-with-at-least-32-chars'
```

!!! warning "SecretStr cannot be pickled"
    `SecretStr` prevents pickling for security reasons. Extract the value with `get_secret_value()` before serializing if needed.

### Truthiness and blank secrets

`SecretStr` follows plain-string truthiness: it is falsy exactly when the value is empty. An all-whitespace value is truthy but blank, so `bool(secret)` alone cannot tell you whether a secret is usable. Use `is_blank()` to treat empty and whitespace-only values the same, without calling `get_secret_value()` or exposing plaintext:

```python
secret = SecretStr("   ")

bool(secret)  # True: non-empty, like any whitespace-only str
secret.is_blank()  # True: empty or Unicode whitespace only

if config.api_key.is_blank():
    raise RuntimeError("API_KEY is missing or blank")
```

`is_blank()` matches `not value.strip()` for every value, including non-breaking and other Unicode whitespace; U+200B ZERO WIDTH SPACE is not whitespace, so a value containing only it is neither falsy nor blank. To reject empty or whitespace-only values at load time instead of checking them after loading, declare the field with [`Field(reject_blank=True)`](validation.md#blank-rejection). U+200B remains valid under that constraint because it is not whitespace.

### Sensitive plain types

When a secret must stay a plain type at runtime — for example a `str` handed to a client that rejects subclasses — use `Field(sensitive=True)` instead of `SecretStr`. Errors, `repr()`, `describe()`, and `.env.example` output mask the value while the field keeps its declared type. See [Field Definitions](fields.md#sensitive-fields).

---

## URL and DSN Types

URL/DSN types work like strings but validate the scheme and provide parsed components as properties. Import them from `dotenvmodel.types`.

=== "HttpUrl"

    Validates `http` and `https` URLs.

    ```python
    from dotenvmodel.types import HttpUrl


    class Config(DotEnvConfig):
        api_url: HttpUrl = Field()
    ```

    ```bash
    # .env
    API_URL=https://api.example.com/v1
    ```

    ```python
    config = Config.load()
    print(config.api_url)  # https://api.example.com/v1
    print(config.api_url.host)  # api.example.com
    print(config.api_url.port)  # None (no explicit port)
    print(config.api_url.path)  # /v1
    ```

=== "PostgresDsn"

    Validates PostgreSQL connection strings. Accepts `postgresql://`, `postgres://`, and SQLAlchemy driver-qualified `postgresql+<driver>://` schemes. Default port: `5432`.

    ```python
    from dotenvmodel.types import PostgresDsn


    class Config(DotEnvConfig):
        database_url: PostgresDsn = Field()
    ```

    ```bash
    # .env
    DATABASE_URL=postgresql://user:pass@localhost:5432/mydb
    ```

    ```python
    config = Config.load()
    print(config.database_url.host)  # localhost
    print(config.database_url.port)  # 5432
    print(config.database_url.database)  # mydb
    print(config.database_url.username)  # user
    print(config.database_url.password)  # pass (URL-decoded)
    ```

    SQLAlchemy's driver-qualified schemes are accepted too: `postgresql+asyncpg://`,
    `postgresql+psycopg://`, `postgresql+psycopg2://`, `postgresql+pg8000://`, and
    any other `postgresql+<driver>` whose driver starts with a letter and contains
    only letters and digits (the scheme is lowercased as usual). `.driver` returns
    the driver name, or `None` for a plain `postgresql://` / `postgres://` DSN:

    ```bash
    # .env
    DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/mydb
    ```

    ```python
    config = Config.load()
    print(config.database_url.driver)  # asyncpg
    print(str(config.database_url))  # postgresql+asyncpg://user:pass@localhost:5432/mydb
    ```

    A driver suffix cannot be empty or use `postgres+<driver>`, a second `+`,
    `-`, `_`, or a leading digit; those forms are rejected when the DSN is
    constructed. Multi-host endpoints, Unix socket query endpoints, `str(dsn)`,
    and password redaction behave exactly as for a plain PostgreSQL scheme.

    The implicit `postgresql+<driver>` grammar is controlled by the class knob
    `allow_driver`, a `bool` that defaults to `True`. An explicit
    `allowed_schemes` entry is always accepted, so `allow_driver = False`
    restricts a subclass to its explicit allowlist (by default the two libpq
    schemes), and pairing it with one driver entry pins that driver:

    ```python
    from typing import ClassVar

    from dotenvmodel import PostgresDsn


    class LibpqDsn(PostgresDsn):
        # Plain postgresql:// and postgres:// only.
        allow_driver: ClassVar[bool] = False


    class AsyncpgDsn(PostgresDsn):
        # Only postgresql+asyncpg:// is accepted.
        allowed_schemes: ClassVar[tuple[str, ...]] = ("postgresql+asyncpg",)
        allow_driver: ClassVar[bool] = False
    ```

    `allow_driver` must be a real `bool`: `1`, `0`, `"false"`, and `None`
    raise `TypeError` naming only the type, both when the subclass is defined
    and, for a later attribute assignment, when the next DSN is constructed.

    libpq's comma-separated multi-host form is accepted too, including IPv6
    literals. Every endpoint is validated when the DSN is constructed, `hosts`
    exposes all of them, and `host`/`port` report the primary (first) one:

    ```bash
    # .env
    DATABASE_URL=postgresql://user:pass@primary.db.internal:5432,replica.db.internal:5433/mydb?target_session_attrs=read-write
    ```

    ```python
    config = Config.load()
    print(config.database_url.hosts)  # (('primary.db.internal', 5432), ('replica.db.internal', 5433))
    print(config.database_url.host)  # primary.db.internal
    print(config.database_url.port)  # 5432
    ```

    An entry without a port resolves to `5432`, and `str(config.database_url)`
    stays the raw connection string for drivers. `.parsed` returns the raw
    `urllib.parse.ParseResult`, whose `.port` is single-host-oriented and on a
    multi-host DSN can raise, return `None`, or report another endpoint's port;
    `.hostname` can likewise be the combined host list. Use `hosts` for endpoints.
    A `;` in a libpq host is data, matching `PQconninfoParse`, so
    `postgresql://host;params/db` reports the host `host;params`.

    libpq's URI query parameters are accepted too: `host=` supplies Unix socket
    directories or TCP hosts, `hostaddr=` IP addresses, and `port=` ports, each
    replacing its authority counterpart. An empty authority is valid when the
    query supplies the endpoint, which is how Unix sockets, Cloud SQL socket
    paths, and PgBouncer deployments are addressed:

    ```bash
    # .env
    DATABASE_URL=postgresql://user:pass@/mydb?host=/var/run/postgresql
    ```

    ```python
    config = Config.load()
    print(config.database_url.hosts)  # (('/var/run/postgresql', 5432),)
    print(config.database_url.host)  # /var/run/postgresql
    print(config.database_url.port)  # 5432
    print(config.database_url.database)  # mydb
    ```

    Within a slot `host` wins over `hostaddr` (libpq's `PQhost()`), so
    `postgresql://db.example.com/db?hostaddr=10.0.0.5` reports host
    `db.example.com`. A single `port=` value broadcasts to every host, a list of
    the same length pairs positionally, an empty slot (`?host=h1,h2&port=,5433`)
    keeps the default port, and an empty `port=` resets authority ports to the
    default. `+` stays literal and `%XX` escapes decode as UTF-8, so
    `?host=/tmp/a+b` and `?host=%2Fvar%2Frun%2Fpostgresql` resolve as libpq reads
    them.

=== "RedisDsn"

    Validates Redis connection strings. Accepts `redis://` and `rediss://` (SSL) schemes. `port` is always an `int`: the URL's explicit port, or the default `6379` when the URL omits one (an explicit `:0` is preserved).

    ```python
    from dotenvmodel.types import RedisDsn


    class Config(DotEnvConfig):
        redis_url: RedisDsn = Field()
    ```

    ```bash
    # .env
    REDIS_URL=redis://localhost:6379/0
    ```

    ```python
    config = Config.load()
    print(config.redis_url.host)  # localhost
    print(config.redis_url.port)  # 6379
    print(config.redis_url.database)  # 0
    ```

!!! info "Available properties"
    All DSN types inherit from `BaseDsn` and provide: `scheme`, `host`, `port`, `path`, `params`, `fragment`, `query`, `query_params`, `username`, `password`. `PostgresDsn` and `RedisDsn` add a `database` property, and `PostgresDsn` adds `hosts`, the ordered `(host, port)` pairs of every endpoint resolved from the authority and any libpq query parameters, plus `driver`, the SQLAlchemy driver name or `None`.

    `fragment` is the raw text after the first `#`, without the `#` itself and without percent-decoding, so `https://host/path#section%201` reads as `section%201`. It is `""` when the URL has no fragment or ends with a bare `#`.

    `params` is the raw text after the first `;` of the last path segment, without the `;` itself, without percent-decoding, with `+` kept literal, and with any later `;` preserved: `https://host/v1;a=1;b=2` reports `path == "/v1"` and `params == "a=1;b=2"`, and `https://host/v1;k=a%20b+c` reads as `k=a%20b+c`. It is populated only for schemes `urllib.parse.urlparse` treats as parameterized (`http`, `https`, `ftp`, and the other members of `urllib.parse.uses_params`); for every other scheme (`postgresql`, `redis`, and custom schemes) it is `""` and `;` stays in `path`.

    A delimiter can be present but empty, and the raw spelling is preserved even when every component reads empty: `https://host/;`, `https://host/?`, `https://host/#`, and `https://host/;?#` all report `params == ""`, `query == ""`, and `fragment == ""` with `path == "/"`, while `str(dsn)` keeps the trailing delimiters verbatim and `.parsed.geturl()` drops them (`https://host/;` re-serializes as `https://host/`). `https://host/;?q=1` reports `params == ""` with `query == "q=1"`, and `https://host/;#f` reports `params == ""` with `fragment == "f"`. An empty component therefore does not prove the delimiter was absent.

    `query_params` is a read-only mapping of the decoded query string: percent escapes are decoded, `+` reads as a space, repeated keys collect into a tuple, and blank values are kept. `?pool=5&tag=a&tag=b` becomes `{"pool": ("5",), "tag": ("a", "b")}`, and neither the mapping nor its tuples can be mutated. A parameter without `=` such as `?flag` is kept with an empty value. For `PostgresDsn`, connection endpoints are resolved per libpq in `hosts` rather than through this generic view.

    For `PostgresDsn` and `RedisDsn`, `port` is typed `int` — the default port fills in when the URL omits one — while `HttpUrl.port` is `int | None`.

    `password` distinguishes an absent password (`None`, e.g. `postgresql://user@localhost/db`) from an explicitly empty one (`""`, e.g. `postgresql://user:@localhost/db`), mirroring `urllib.parse`. An empty password is not a secret: it never appears in `iter_sensitive_values()` and `redact_url_password()` leaves `user:@host` unmasked rather than fabricating `***`.

    `username`, `password`, and the `PostgresDsn.database` name are percent-decoded with `urllib.parse.unquote`: `%40` reads as `@`, `+` stays literal (it only means space in form encoding), double escapes decode once (`%2540` reads as `%40`), malformed escapes such as `%ZZ` are kept as-is, and valid hex escapes representing invalid UTF-8 bytes such as `%FF` are replaced with `U+FFFD` under `urllib.parse.unquote`. `username` likewise distinguishes an absent username (`None`) from an explicitly empty one (`""`, e.g. `postgresql://:@localhost/db`). The wire-level forms are untouched: `.parsed.username` and `str(dsn)` keep the raw percent-encoded form, while `repr(dsn)` preserves that encoding and masks the password. `PostgresDsn.database` strips the leading `/` from the path before decoding, so `postgresql://host/%2Fslashdb` reads as `/slashdb`.

    `.parsed` is the raw `urllib.parse.ParseResult`, exposing the un-decoded wire-level components before `BaseDsn` applies defaults or decoding (for example, `https://host/v1;a=1` has `.parsed.path == "/v1"` and `.parsed.params == "a=1"`). See `params` above for how `;` is split by scheme.

    Strict origin validation should allowlist the exact raw spelling alongside parsed component checks, because each view normalizes or drops something the other keeps:

    ```python
    from dotenvmodel.types import HttpUrl

    allowed_origins = {"https://api.example.com"}


    def is_allowed_origin(url: HttpUrl) -> bool:
        return (
            url.scheme == "https"
            and url.host == "api.example.com"
            and url.port is None
            and url.username is None
            and url.password is None
            and url.path in ("", "/")
            and not url.params
            and not url.query
            and not url.fragment
            and str(url) in allowed_origins
        )
    ```

    Note the policy boundaries: `HttpUrl.port` is `None` when the URL omits the port and `443` when it spells one, so a port check must decide how both spellings are treated. Uppercase input (`HTTPS://API.EXAMPLE.COM`) normalizes `scheme` and `host` while failing the exact raw match, which makes `str(url) in allowed_origins` the decisive raw-spelling check. IPv6 allowlist entries need their brackets (`https://[::1]`). Neither `.parsed.geturl()`, which lowercases the scheme and drops empty delimiters, nor `f"{url.scheme}://{url.parsed.netloc}"`, which lowercases the scheme and retains the netloc's raw port and host spelling (empty ports like `https://example.invalid:`, leading-zero ports like `:0443`, and raw host casing), proves a canonical origin: semantic web-origin equivalence (case-insensitive scheme and host, default-port folding) needs its own explicit policy.

!!! note "Port and host validation"
    A malformed or out-of-range port (anything outside `0`–`65535`) is rejected when the DSN is constructed, not lazily on first access. An explicit `:0` is preserved rather than replaced by the default port.

    `HttpUrl` and `RedisDsn` accept exactly one host: a comma-separated host list (`http://h1,h2/path`, `redis://h1:6379,h2:6380/0`) or an empty hostname (`http://user:pass@/`, `redis://:6379/0`) is rejected. A literal `;` in the host and port segment is rejected as well (`http://host;params`, `http://host;other:80`, `http://host:80;other`), because a driver or intermediary can read it as an extra endpoint or parameter. `;` remains legal in the userinfo, path, query, and fragment (`http://u:p;w@host/v1;a=1?q=a;b#f;g`), and the percent-encoded `%3B` remains a valid host character. `PostgresDsn` is the exception: libpq reads `;` in a host as data, so it keeps accepting `postgresql://host;params/db`, and only a `;` in the port position is an invalid port. Commas remain legal inside the userinfo (`http://u,1:p,w@example.com/path`). They do not read query endpoint parameters, so `http:///path?host=example.com` and `redis:///0?host=localhost` are rejected as hostless.

    All DSN types reject surrounding whitespace (ASCII or Unicode) and ASCII C0/DEL control characters (`< 0x20` or `0x7F`) anywhere in the raw value before parsing: stdlib parsing silently strips some of them while the string passed to a driver or HTTP client keeps them. A `scheme://` authority also rejects any whitespace in its host and port segment (`http://exa mple.test`, `http://example.test: 80`), while spaces inside userinfo (such as a password, e.g. `http://user:my pass@example.test`) remain accepted. If environment variables or secret-manager values may contain leading or trailing whitespace, opt into trimming before DSN validation with `Field(strip=True)` or `strip_strings = True` (see [String Stripping](fields.md#string-stripping)).

    `PostgresDsn` additionally accepts libpq's comma-separated multi-host form and validates every endpoint, including IPv6 literals (`postgresql://[::1],[2001:db8::1]/db`). Its query endpoint parameters are validated under the same rules at construction: an empty host (`?host=`, `postgresql://localhost/db?host=`), an empty slot with no `hostaddr=` fallback (`?host=h1,,h2`), a count mismatch (`?host=h1,h2&hostaddr=10.0.0.1`, `?host=h1,h2&port=5432,5433,5434`), a malformed escape or control character, a port outside `0`–`65535`, and a non-IP `hostaddr=` all fail immediately rather than at connect time.

### Custom DSN types

`BaseDsn` is exported from the package root. Subclass it to add a DSN type with
its own schemes and parsed components; it works as a `DotEnvConfig` field type
like the built-in ones:

```python
from typing import ClassVar

from dotenvmodel import BaseDsn, DotEnvConfig, Field


class GrpcDsn(BaseDsn):
    allowed_schemes: ClassVar[tuple[str, ...]] = ("grpc", "grpcs")
    require_host: ClassVar[bool] = True
    default_port: ClassVar[int | None] = 443


class Config(DotEnvConfig):
    grpc_endpoint: GrpcDsn = Field()
```

The three knobs are class-level configuration declared as `ClassVar[...]`. A
subclass may override them with a plain assignment or repeat the parent
annotation; both type-check, and `default_port` stays `int | None` so a
`default_port = None` override remains valid (on `PostgresDsn` and `RedisDsn`,
whose `port` property is typed `int`, setting `default_port = None` falls back
at runtime to `5432` and `6379` respectively).

A subclass keeps the built-in validation and its credential-free `ValueError`
diagnostics when it inherits a single built-in family's construction, parsing,
and validation hooks unchanged (under the plain `type` metaclass) and sets its
declarative knobs with valid plain shapes: an exact `tuple` of canonical
lowercase RFC 3986 scheme names (`[a-z][a-z0-9+.-]*`) for `allowed_schemes`, a
real `bool` for `require_host`, `int | None` for `default_port`, and (for
`PostgresDsn`) a real `bool` for `allow_driver`. For such a subclass, a
rejected value reports the same credential-free message as the built-in types
(`URL scheme must be grpc or grpcs, got: https`, `URL must have a host`, or
`URL contains an invalid port; expected an integer from 0 to 65535`) with the
value masked. A declarative subclass of `HttpUrl`, `PostgresDsn` (such as one
with `allow_driver = False` or an `allowed_schemes` entry pinning a driver), or
`RedisDsn` behaves the same way. Non-canonical `allowed_schemes` entries (such
as uppercase names or entries containing `:`, `/`, or `@`) fall back to the
generic `Invalid <Type> value` message, while canonical lowercase scheme names
are echoed in scheme diagnostics, so keep secrets out of them.

Override `_parse_url`, `_is_allowed_scheme`/`_validate_scheme`, or
`_validate_authority` for scheme or authority rules beyond the built-ins. Such
a subclass is arbitrary code, so a construction failure (`TypeError` or
`ValueError`) is reported with the value masked and a generic
`Invalid <Type> value` diagnostic: its own error message is never surfaced,
because it may quote the credential-bearing input. The generic diagnostic also
covers a subclass that defines its own `__new__` or `__init__`, carries a
custom metaclass, combines built-in families, or sets a knob outside the plain
shapes above (a non-`tuple` or non-canonical `allowed_schemes`, a non-`bool`
`require_host`, a `default_port` that is neither an `int` nor `None`, or a
`PostgresDsn` subclass whose `allow_driver` is mutated to a non-`bool` after
class definition; setting a non-`bool` `allow_driver` in the class body raises
`TypeError` immediately at class definition).

---

## JSON Parsing

Use `Json[T]` (or bare `Json`) to parse JSON strings into Python objects. The inner type controls shape validation:

- `Json[dict]` / `Json[dict[K, V]]` — validates the parsed result is a dict (element types are not checked)
- `Json[list]` / `Json[list[T]]` — validates the parsed result is a list (element types are not checked)
- Bare `Json`, `Json[Any]`, and other inner types — accepts any valid JSON value without shape validation

An empty value (`ALLOWED_ROLES=`) parses as an empty collection for the container shapes — `Json[list]`/`Json[list[T]]` become `[]` and `Json[dict]`/`Json[dict[K, V]]` become `{}` — without invoking a `default_factory`. Bare `Json` and scalar `Json[T]` fields have no container shape, so they follow the defaulted-scalar rule instead — and a whitespace-only value takes the same unset path for them, while the container shapes reject it as invalid JSON.

A parse failure or root-container mismatch raises `TypeCoercionError` with the parser's line/column detail or the expected container in `error_msg`. The error's `value` is `None` and the raw payload is never attached to the exception or its chain, so a malformed JSON secret does not reach logs or error reports. Declare `Field(sensitive=True)` to replace even that diagnostic with the generic sensitive-field message.

```python
from typing import Any

from dotenvmodel import DotEnvConfig, Field
from dotenvmodel.types import Json


class Config(DotEnvConfig):
    # JSON object
    feature_flags: Json[dict[str, bool]] = Field()

    # JSON array
    allowed_roles: Json[list[str]] = Field()

    # JSON without shape validation
    raw_config: Json[Any] = Field()
```

```bash
# .env
FEATURE_FLAGS={"new_ui": true, "beta_api": false}
ALLOWED_ROLES=["admin", "user", "guest"]
RAW_CONFIG={"nested": {"value": 42}}
```

```python
config = Config.load()
assert config.feature_flags == {"new_ui": True, "beta_api": False}
assert config.allowed_roles == ["admin", "user", "guest"]
assert config.raw_config == {"nested": {"value": 42}}
```

!!! tip "Json vs comma-separated lists"
    Use `Json[list[str]]` when values may contain commas or need complex structure. Use `list[str]` with `separator` for simple comma-separated values — it's lighter weight.

!!! warning "A JSON array in a delimited collection"
    A delimited collection splits on its separator, so `ALLOWED_ROLES=["admin", "user"]` declared as `list[str]` loads literal `'["admin"'` and `'"user"]'` items. dotenvmodel logs one warning whenever a delimited collection's input parses as a JSON array, naming the field, its environment variable, the container kind, and the separator, and recommending `Json[list]`. The message names no part of the value, so it is safe on a sensitive field. It never fires when coercion itself fails, on an input longer than 65,536 characters, or when the bracketed text is not a JSON array (for example `[::1]` or `[INFO]`).

---

## Optional Types

Optional types automatically default to `None` when declared with `Field()` or a bare annotation (no explicit default). Both modern union syntax (`str | None`) and `Optional[str]` from `typing` work. To keep an `Optional` field required instead, mark it explicitly with `Field(...)`, `Required`, or bare `...`:

```python
from typing import Optional


class Config(DotEnvConfig):
    # These automatically default to None — no need for default=None
    optional_value: str | None = Field()
    optional_port: int | None = Field()

    # Using Optional from typing also works
    optional_name: Optional[str] = Field()

    # You can still provide explicit defaults
    optional_with_default: str | None = Field(default="custom")

    # Explicit required markers keep an Optional field required
    # (Field(...), Required, and bare ... behave identically)
    # required_optional: str | None = Field(...)
```

```python
config = Config.load()  # No env vars set
assert config.optional_value is None
assert config.optional_port is None
assert config.optional_name is None
assert config.optional_with_default == "custom"
```

!!! warning "Other non-optional unions not supported"
    Unions with more than one non-`Literal` type, such as `str | int` or `Union[str, int]`, are **not** supported. A single scalar type paired with `Literal` sentinels is supported — see [Disjoint Literal Unions](#disjoint-literal-unions). For any other combination, use a single type (typically `str`) and handle conversion in your application code.

---

## Enum Types

Enum fields are coerced by matching the environment variable string against enum member **values** (case-sensitive) or **names** (case-insensitive).

```python
from enum import Enum


class LogLevel(Enum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class Config(DotEnvConfig):
    log_level: LogLevel = Field(default=LogLevel.INFO)
```

```bash
# .env — match by value (case-sensitive)
LOG_LEVEL=debug

# or match by name (case-insensitive)
LOG_LEVEL=DEBUG
```

```python
config = Config.load()
assert config.log_level == LogLevel.DEBUG
```

!!! tip "Enum in describe output"
    When you use `describe()` or `generate_env_example()`, enum types display their allowed values automatically (e.g., `LogLevel (debug, info, warning, error)`).

Optional enums also work:

```python
class Config(DotEnvConfig):
    log_level: LogLevel | None = Field(default=None)
```

!!! note "Blank values and defaults"
    A **defaulted, non-`Optional`** `Enum` field treats a blank value (`LOG_LEVEL=` or `LOG_LEVEL="   "`) as unset and resolves its default, which is then validated like any other value. A **required** non-`Optional` `Enum` field raises `TypeCoercionError` instead. An `Optional` `Enum` maps `LOG_LEVEL=` to `None` when not explicitly required — an explicitly required `Optional` (`Field(...)`, `Required`, or bare `...`) raises `MissingFieldError` on `""`, and unmatched whitespace (`LOG_LEVEL="   "`) raises `TypeCoercionError` on any `Optional` `Enum`. A member whose value is `""` — or whitespace, for an `Enum` or `StrEnum` — still matches before blank handling and before [stripping](fields.md#string-stripping), so enums that deliberately declare a blank value remain loadable.

---

## Literal Types

A `Literal` field accepts only its declared members. String members match the environment value exactly, and a `Literal` whose members are all strings is a string-like field: it honours [string stripping](fields.md#string-stripping), except that a value which already is a declared member is taken verbatim rather than stripped.

```python
from typing import Literal


class Config(DotEnvConfig):
    env_prefix = "APP_"
    mode: Literal["fast", "slow"] = Field(default="slow")
```

```bash
# .env
APP_MODE=fast
```

```python
config = Config.load()
assert config.mode == "fast"
```

### Non-string members

Members do not have to be strings. A value from the environment matches a non-string member by **exact type**:

- `int` members parse the value as an integer (`Literal[2, 3]` with `REPLICAS=3` → `3`);
- `bool` members accept the same true/false spellings as `bool` fields (`Literal[True, False]` with `ENABLED=yes` → `True`);
- `Enum` members match by value, or by name case-insensitively, just like `Enum` fields;
- `bytes` members compare the value's UTF-8 encoding (`Literal[b"x"]` with `X=x` → `b"x"`).

An exact plain-string member always wins when a value could match both spellings: `Literal[1, "1"]` with the value `"1"` produces the string `"1"`, not `1`. In `.env.example` output, a default whose rendered spelling would not reload as that member uses `<<set per environment>>` rather than a plausible incorrect line. This covers exact-string capture, ambiguous multi-type matches, unquoted text that dotenv would trim or parse as a quote/comment, a blank non-string member capturing a non-Optional `None` default's empty line, and empty or `None` collection items (which cannot share the empty collection's spelling).

When a value matches members of more than one type — `Literal[1, True]` or `Literal[0, False]` with `"1"`/`"0"` — the load fails with a `TypeCoercionError` naming the matched types instead of silently picking one:

```python
# TypeCoercionError:
# Error: Ambiguous value: it matches members of type bool, int.
#        The external value must match exactly one Literal member type
```

A value matching no member raises `TypeCoercionError` as well — including `""`, which is never reinterpreted as `False` for `Literal[True, False]` or as `None` for `Literal[None, ...]`.

!!! tip "Blank values and defaults"
    A **defaulted, non-`Optional`** `Literal` field treats a blank value (`MODE=` or `MODE="   "`) as unset and resolves its default, which is then validated like any other value. A **required** non-`Optional` `Literal` field raises `TypeCoercionError`. An `Optional` `Literal` maps `MODE=` to `None` when not explicitly required — an explicitly required `Optional` (`Field(...)`, `Required`, or bare `...`) raises `MissingFieldError` on `""`, and unmatched whitespace (`MODE="   "`) raises `TypeCoercionError` on any `Optional` `Literal` (unless stripping reduces it to `""` or the whitespace string is a declared member).

`Literal` works inside collections too — `list[Literal[2, 3]]` with `REPLICAS=2,3` → `[2, 3]`.

---

## Disjoint Literal Unions

A union that pairs `Literal` sentinels with exactly one scalar type is supported. `int | Literal["auto"]` accepts either a declared member or a value the scalar arm parses; arm order does not matter.

```python
from datetime import timedelta
from typing import Literal


class Config(DotEnvConfig):
    env_prefix = "APP_"
    workers: int | Literal["auto"] = Field(default="auto", ge=1)
    timeout: timedelta | Literal["never"] | None = Field(default=None)
    tier: Literal["free"] | int = Field(default=1)
```

```bash
# .env — either arm may supply the value
APP_WORKERS=auto       # the Literal sentinel
APP_TIER=3             # a value for the scalar arm
APP_TIMEOUT=PT30S      # a timedelta in its wire form
# APP_TIMEOUT=never    # alternatively, the sentinel
```

```python
config = Config.load()
assert config.workers == "auto"
assert config.tier == 3
assert config.timeout == timedelta(seconds=30)
```

- **Supported scalar arms:** `int`, `float`, `Decimal`, `bool`, `date`, `datetime`, `timedelta`, `UUID`, and non-sensitive `Enum` subclasses (`Enum`, `StrEnum`, `IntEnum`, `Flag`, `IntFlag`).
- **Sentinel members:** `str`, `int`, `bool`, `bytes`, or a non-sensitive `Enum` member, matched exactly as in [Literal Types](#literal-types). The `Literal` members may be split across several arms of one union (`Literal["a"] | Literal["b"] | int`).
- **`None`** is a separate union arm (`Scalar | Literal[...] | None`) meaning the field is optional; it is not a `Literal` member.
- **Unambiguous by construction.** A declaration in which a sentinel's value or wire spelling would also be parsed by the scalar arm is rejected at class definition with `TypeError` and again at load with `TypeCoercionError`: `int | Literal["123"]`, `bool | Literal["yes"]`, `float | Literal["nan"]`, `timedelta | Literal["10s"]`, and `Enum | Literal["red"]` are all ambiguous.
- **Not supported:** `str` and `Path` scalar arms (their wire grammar is unconstrained), annotation-sensitive types (`SecretStr`, DSNs, sensitive enums or literals), collections, `Json`, nested configs, and unions with more than one non-`Literal` scalar. Collections of a valid union work — `list[int | Literal["auto"]]` splits and coerces each element.
- **Constraints follow the scalar arm:** numeric bounds use the scalar's family, `finite` applies when the scalar is `float`/`Decimal`, `uuid_version` when it is `UUID`, and string constraints (`min_length`, `max_length`, `regex`, `starts_with`, `ends_with`) only when the scalar is a `StrEnum` or `str`-mixing `Enum`. `reject_blank` is not among them: the declaration guard pins it to exact `str` and `SecretStr` annotations, so a disjoint union cannot declare it (see [Blank Rejection](validation.md#blank-rejection)). Collection-size constraints and Path existence checks are rejected at class definition; `choices` applies to both arms.
- **Arm-aware stripping:** a value that already is a declared member is taken verbatim; otherwise [string stripping](fields.md#string-stripping) applies when it selects a plain-`str` member, or to a `date` or string-like `Enum` scalar. Other scalar arms (`int`, `datetime`, `UUID`, …) receive the text untouched, exactly as a standalone field of that type would.
- **Blanks and defaults:** a blank value follows the scalar arm for non-string scalars (`APP_WORKERS=` resolves the default, or raises `MissingFieldError` when required), a `bool` arm keeps its own blank-value contract, and an optional union maps `""` to `None`. On a non-optional union, a blank declared as a `Literal` member still wins.
- **Sensitivity:** `Field(sensitive=True)` masks the default, the `Literal` members in `describe()`, and the `choices:` line. Sentinels cannot come from a sensitive type, and a sensitive field's `TypeCoercionError` never echoes a member value.
- **Describe and templates:** `describe()` renders the scalar arm plus one flattened `Literal[...]` with `| None` last (`int | Literal[auto] | None`), lists the sentinels in `choices:` for an `Enum` scalar, and `.env.example` writes a line proven to load back to the exact default — or `<<set per environment>>` when the renderer cannot prove that round trip (including when external-only before-hooks make the generated value's behaviour unpredictable).

---

## Type Aliases

Field annotations may be [PEP 695 type aliases](https://docs.python.org/3/reference/compound_stmts.html#type) (`type Port = int`) or `typing_extensions.TypeAliasType` objects. An alias is transparent everywhere the underlying type would be: loading, coercion, constraints, sensitive-value redaction, `describe()`, and `.env.example` generation all see through it.

If an alias cannot be resolved while the class is being defined, its declaration checks run when it resolves at load instead; those load-time declaration failures raise `TypeCoercionError` rather than the class-definition `TypeError`.

```python
type Port = int
type Mode = Literal["fast", "slow"]


class Config(DotEnvConfig):
    env_prefix = "APP_"
    port: Port = Field(default=8000)
    mode: Mode = Field(default="slow")
```

Aliases compose with the rest of the type system:

- **Generic aliases** substitute their parameters (`type Id[T] = T`, `type Swap[A, B] = dict[B, A]`);
- **Chained aliases** resolve through each other (`type PortChain = Port`);
- **Containers, `Optional`, and `Json[...]` payloads** accept aliased arguments (`list[Port]`, `MaybePort` for `int | None`, `Json[JsonDict]`), including recursive JSON payloads;
- **Sensitive types** (`SecretStr`, DSNs) stay redacted behind an alias — errors and describe output mask the value, and an alias that cannot be resolved fails closed as sensitive.

A nested config section reached through an alias is still a nested section:

```python
class Database(DotEnvConfig):
    env_prefix = "DB_"
    port: Port = Field(default=5432)


type DatabaseSection = Database


class Config(DotEnvConfig):
    env_prefix = "APP_"
    db: DatabaseSection = Field(default_factory=Database)
```

The section loads from its own `DB_` prefix, `describe()` expands it like any other nested section, and it takes part in nested policy inheritance — the section inherits the enclosing section's `strip_strings`, `url_unquote_secrets`, `interpolate_values`, and `allow_non_finite` unless it declares its own, as described in [String Stripping](fields.md#string-stripping) and [Numeric Finiteness](fields.md#numeric-finiteness).

A self-referential alias (`type X = X`, or a cycle through several aliases) fails with a clear resolution error naming the alias chain instead of hanging or raising `RecursionError`. A generic alias used without its parameters (`BadArity` for `type Id[T] = T`) is rejected the same way.

---

## Pydantic v2 Integration

`SecretStr`, the DSN types, and `DotEnvConfig` subclasses embed directly in
Pydantic v2 `BaseModel` definitions. Pydantic stays optional: nothing is added
to the package's runtime dependencies, and importing `dotenvmodel` never
imports Pydantic. The hooks require Pydantic 2.10.4 or newer; that floor is
installed as a development dependency for the test suite.

```python
from pydantic import BaseModel

from dotenvmodel import DotEnvConfig, Field, HttpUrl, SecretStr


class Database(DotEnvConfig):
    url: HttpUrl = Field()
    password: SecretStr = Field()


class Settings(BaseModel):
    app_name: str
    api_key: SecretStr
    database: Database


settings = Settings.model_validate(
    {
        "app_name": "billing",
        "api_key": "sk-live-example",
        "database": {
            "url": "https://db.example.com",
            "password": "hunter2",
        },
    }
)
print(settings.model_dump(mode="json"))
# {'app_name': 'billing', 'api_key': '**********',
#  'database': {'url': 'https://db.example.com', 'password': '**********'}}
```

A field validated from a mapping runs `DotEnvConfig.load(..., overrides=...)`
with every load knob pinned: no `.env` file is read, `os.environ` supplies no
values, and `ENV`, `DOTENV_DIR`, and a class's `env_selector_var` are ignored.
Mapping keys are Python field names, and values follow the
[override contract](loading.md#layered-overrides) with JSON-boundary
normalization: a top-level scalar or string-coercible collection accepts a raw
string and coerces it, JSON-decoded `list` arrays normalize to declared `set`,
`frozenset`, and `tuple` fields (enforcing fixed-length tuple arity), and plain
strings inside collections (`list[SecretStr]`, `dict[str, HttpUrl]`, and so on)
construct the declared `SecretStr` or `BaseDsn` instances safely so
`model_validate_json(model.model_dump_json())` round-trips cleanly.

An already-loaded config instance is accepted by identity: validation returns
the same object without reloading it, reading a dotfile, or re-running
`post_load()`. A config instance that was never loaded — a bare `Database()`,
or a loaded root whose declared nested section was replaced with an unloaded
one — is rejected with a `pydantic.ValidationError` naming the instance or the
dotted path of the unloaded nested section (for example
`nested section 'database.credentials' is not loaded`), because an unloaded
instance's fields are unpopulated placeholders rather than configuration.

Serialization depends on the mode:

- `model_dump(mode="python")` returns a dict of field values, preserving
  `SecretStr` and `BaseDsn` instances; a nested section becomes a nested dict.
- `model_dump(mode="json")` and `model_dump_json()` mask `SecretStr` values,
  any field declared `Field(sensitive=True)`, and a field type the canonical
  sensitivity check flags as holding a secret (a collection such as
  `list[SecretStr]`, or a secret-bearing `Enum`), replacing the whole value
  with `**********`. A nested section declared `Field(sensitive=True)` is
  replaced as one whole value, so its fields never appear individually. A
  scalar DSN is serialized as its raw connection string (not its
  `repr`-redacted form), so it round-trips through `model_validate_json`.
  Declare `Field(sensitive=True)` on a DSN field to mask it instead.
- `model_json_schema()` reports
  `{"type": "string", "format": "password", "writeOnly": true}` for
  `SecretStr` and `{"type": "string", "format": "uri"}` for DSNs. A config
  is an object with `additionalProperties: false` whose properties mirror its
  fields: validation mode lists required fields and sections in `required` and
  omits `Literal` and `Enum` member values from the declared leaf annotations
  of a nested section marked `Field(sensitive=True)` (including inside unions,
  `Annotated`, and generic collections; external nested Pydantic `BaseModel`
  schemas referenced by a leaf are not rewritten), while serialization mode
  describes the dumped field types (including string masks for whole-value
  sensitive fields) with every declared field present.

Any section instance loaded inside a `Field(sensitive=True)` mount, including
deeper nested child sections, carries that inherited sensitivity after it is
extracted. Serializing that instance on its own (for example through a host
model holding `app.creds` or `TypeAdapter(Creds).dump_json(app.creds)`) or
grafting it onto a non-sensitive field of another config fails closed in JSON
mode with a `pydantic_core.PydanticSerializationError` (a `ValueError`
subclass) whose message names the class and no value. A config holding a
grafted sensitive child on a non-sensitive field has no JSON form: dump it in
Python mode (`model_dump(mode="python")`), serialize the original
declared-sensitive root config where applicable, or declare the receiving
field `Field(sensitive=True)` so JSON mode masks that field as a whole.
`model_dump(mode="python")` keeps returning live values, and the same section
class loaded on its own or mounted publicly elsewhere serializes to a JSON
object as usual.

A `DotEnvModelError` raised while loading the config becomes a
`pydantic.ValidationError` with a mapping-oriented, already-redacted
diagnostic naming the Python field key, and Pydantic's echoed `input_value` is
a value-free placeholder rather than the mapping. An exception dotenvmodel does
not translate — a programming error inside `post_load()`, for example —
propagates unchanged. The same placeholder covers a rejected config instance:
every config mapping and config instance this hook receives is echoed as
`<redacted config mapping>` or `<redacted config instance>`, so a rejected
instance's field values — including a plaintext secret held in a plain `str`
field — never appear in the message, `errors()`, `json()`, or an exception
chain.

Every error these hooks raise replaces the input Pydantic would echo with the
shared mask, so a rejected `SecretStr` or DSN value never appears in
`input_value`, `errors()[...]["input"]`, or an exception chain. `SecretStr`
implements `__len__` and `lax_or_strict_schema`, so Pydantic's
`Field(min_length=...)`, `Field(max_length=...)`, `Field(strict=True)`, and
`StringConstraints(min_length=..., max_length=..., strict=True)` enforce
constraints on both raw strings and `SecretStr` instances and raise a
structured `ValidationError` (`too_short` / `too_long`), matching native
`pydantic.SecretStr`. String-only Pydantic constraints such as
`Field(pattern=...)` apply after the type hook against a `str` schema and are
not supported directly on `SecretStr` (matching native `pydantic.SecretStr`);
declare `dotenvmodel.Field(regex=...)` on a `DotEnvConfig` field or attach a
validator on the host model instead. A constraint or validator the host model
composes *outside* the type — `Field(min_length=...)`, `Annotated[SecretStr,
AfterValidator(...)]`, `@field_validator`, `@model_validator` — runs after the
hook has succeeded, and Pydantic reports it against the input the model itself
received, exactly as it does for Pydantic's own `SecretStr`. Such a model owns
that echo: declare `ConfigDict(hide_input_in_errors=True)` to keep it out of
the rendered message, and read `errors()` / `json()` with
`include_input=False` when the structured form is logged. A non-config sibling
in a host-declared union has the same ownership boundary: in `Config | int`,
for example, every config branch redacts its own input, but the `int` branch
receives the original mapping or instance and may render its values. Apply the
same host configuration and structured-error filtering when using such unions.

---

## See Also

- [Field Definitions](fields.md) — how to define fields with `Field()`
- [Validation](validation.md) — constraints for all types
- [Types API](../api-reference/types.md) — auto-generated API reference
