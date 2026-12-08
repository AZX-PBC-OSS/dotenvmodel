"""Special types for dotenvmodel."""

import inspect
import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Self, get_origin
from urllib.parse import ParseResult, unquote, urlparse
from uuid import UUID

from typing_extensions import TypeForm

from dotenvmodel._constants import SENSITIVE_MASK
from dotenvmodel._redaction import redact_url_password
from dotenvmodel.exceptions import TypeCoercionError


class SecretStr:
    """A string type that hides its value in logs and repr output.

    Use this for sensitive data like API keys, passwords, and tokens to prevent
    them from appearing in logs, error messages, or debugging output.

    When to use:
        - For API keys, passwords, tokens, and other secrets
        - When config values might be logged or printed
        - When you want to prevent accidental secret exposure in repr/str

    When NOT to use:
        - For non-sensitive values (use `str` instead)
        - When you need to pickle the value (SecretStr prevents pickling for security)

    Security features:
        - Hidden in str/repr output (shows `**********`)
        - Name-mangled attribute to prevent accidental access
        - Prevents pickling to avoid serialization leaks
        - Immutable to prevent modification after creation
        - Constructed only from `str` (anything else raises `TypeError`),
          so a `SecretStr` can never nest inside another and
          `get_secret_value()` always returns `str`

    Example:
        ```python
        class Config(DotEnvConfig):
            api_key: SecretStr = Field()
            password: SecretStr = Field(min_length=8)

        config = Config.load()
        print(config.api_key)                    # SecretStr('**********')
        print(repr(config.api_key))              # "SecretStr('**********')"
        print(config.api_key.get_secret_value()) # 'actual-secret-key'
        ```

    See Also:
        - [`Field`][dotenvmodel.fields.Field]: For defining SecretStr fields with constraints.
    """

    __slots__ = ("__secret",)

    # Declared for type checkers; name-mangles to _SecretStr__secret, matching
    # the slot set in __init__ (object.__setattr__ bypasses the immutable guard).
    __secret: str

    def __init__(self, value: str) -> None:
        # Anything but str — most importantly another SecretStr — would nest
        # silently: get_secret_value() would then return the inner object
        # instead of a str, breaking every str-assuming consumer far away.
        if not isinstance(value, str):
            raise TypeError(f"SecretStr must be constructed with str, got {type(value).__name__}")
        object.__setattr__(self, "_SecretStr__secret", value)

    def get_secret_value(self) -> str:
        """Get the actual secret value."""
        return self.__secret

    def __str__(self) -> str:
        return SENSITIVE_MASK

    def __repr__(self) -> str:
        return f"SecretStr('{SENSITIVE_MASK}')"

    def __setattr__(self, name: str, value: object) -> None:
        """Prevent attribute modification."""
        raise AttributeError("SecretStr is immutable")

    def __delattr__(self, name: str) -> None:
        """Prevent attribute deletion."""
        raise AttributeError("SecretStr is immutable")

    def __reduce__(self) -> tuple:
        """Prevent pickling by raising an error."""
        raise TypeError(
            "SecretStr cannot be pickled for security reasons. "
            "Extract the secret value with get_secret_value() before pickling if needed."
        )

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        """Return self: an immutable value is safe to share across copies.

        Without this, ``copy.deepcopy`` falls back to ``__reduce_ex__`` and
        trips the ``__reduce__`` anti-pickling guard. The pickling guard
        exists to keep secrets out of serialized output; ``deepcopy`` is
        in-memory and never leaves the process, so sharing the instance
        leaks nothing. Safe because the value is immutable: ``__slots__``
        is fixed and ``__setattr__``/``__delattr__`` raise.

        Absent this method, ``load()`` raises ``TypeError`` when all four
        of these hold — each one alone is enough to keep it working, which
        is why the failure looks arbitrary from the outside:

        1. The field declares a literal ``default=`` (a ``default_factory``
           result is handed out uncopied, so it never reaches ``deepcopy``).
        2. The env var is absent, so ``get_default()`` actually runs.
        3. The ``SecretStr`` sits *inside* a container. A scalar
           ``SecretStr`` default is an exact-type member of
           ``_IMMUTABLE_DEFAULT_TYPES`` and takes the zero-copy fast path;
           its container is not, so ``deepcopy`` recurses into the items.
        4. Something calls ``load()`` / ``load_from_dict()`` / ``reload()``
           / ``cached()``.

        ``copy.deepcopy`` never dispatches here for a bare ``SecretStr`` —
        it dispatches on the container, and ``_deepcopy_list``/``_dict``
        recurse into the items. Hence condition 3: the scalar case works
        precisely because this method is never consulted.
        """
        return self

    def __eq__(self, other: object) -> bool:
        if isinstance(other, SecretStr):
            return self.__secret == other.__secret
        return False

    def __hash__(self) -> int:
        return hash(self.__secret)


class BaseDsn(str):
    """Base class for DSN (Data Source Name) types.

    This base class provides common URL validation and parsing functionality
    that can be extended by specific DSN types. You typically don't use this
    directly — use `HttpUrl`, `PostgresDsn`, or `RedisDsn` instead.

    When to subclass:
        - When you need a custom DSN type with specific scheme validation
        - When you need parsed URL components as properties

    Class Attributes:
        allowed_schemes: Tuple of allowed URL schemes (e.g., ("http", "https"))
        require_host: Whether the URL must have a host/netloc component (default True)
        default_port: Default port number when not specified in the URL

    Properties:
        parsed: The `urllib.parse.ParseResult` for the URL
        scheme: URL scheme (e.g., "https")
        host: URL hostname
        port: URL port number (or `default_port` if not specified)
        path: URL path
        query: URL query string
        username: URL username (or None)
        password: URL password, URL-decoded (or None)

    See Also:
        - [`HttpUrl`][dotenvmodel.types.HttpUrl]: For HTTP/HTTPS URLs.
        - [`PostgresDsn`][dotenvmodel.types.PostgresDsn]: For PostgreSQL DSNs.
        - [`RedisDsn`][dotenvmodel.types.RedisDsn]: For Redis DSNs.
    """

    # Class attributes that subclasses should override
    allowed_schemes: tuple[str, ...] = ()
    require_host: bool = True
    default_port: int | None = None

    def __new__(cls, value: str) -> Self:
        """Validate and create DSN instance."""
        try:
            parsed = urlparse(value)
        except ValueError:
            # NFKC validation can quote the raw netloc, including a password.
            # Assign a sentinel and raise only after leaving the except block.
            parsed = None
        if parsed is None:
            raise ValueError("URL is malformed")

        # Check for scheme
        if not parsed.scheme:
            schemes_str = " or ".join(cls.allowed_schemes)
            raise ValueError(f"URL must have a scheme ({schemes_str})")

        # Validate scheme
        if cls.allowed_schemes and parsed.scheme not in cls.allowed_schemes:
            schemes_str = " or ".join(cls.allowed_schemes)
            raise ValueError(f"URL scheme must be {schemes_str}, got: {parsed.scheme}")

        # Check for host if required
        if cls.require_host and not parsed.netloc:
            raise ValueError("URL must have a host")

        # Validate the port eagerly. urlparse validates it lazily through the
        # `.port` accessor, whose ValueError can quote the text occupying the
        # port position — a netloc missing its "@host" puts the plaintext
        # password there. Raise outside the except so __cause__/__context__
        # stay empty and the quoted text cannot ride along.
        invalid_port = False
        try:
            _ = parsed.port
        except ValueError:
            invalid_port = True
        if invalid_port:
            raise ValueError("URL contains an invalid port; expected an integer from 0 to 65535")

        return str.__new__(cls, value)

    def __repr__(self) -> str:
        """Return a redacted ``repr`` with any password masked.

        Only ``repr`` is overridden. ``str(dsn)`` and the raw buffer remain the
        real connection string so the DSN stays usable with database drivers
        (``create_engine(str(url))``, ``redis.from_url(str(url))``, etc.). This
        masks the accidental-display path (``repr(config)``, debuggers, ``%r``
        logging) without breaking functionality. Values that must never appear
        in serialized output (``json.dumps``, ``.encode()``) should use
        ``SecretStr`` instead.
        """
        return repr(redact_url_password(str.__str__(self)))

    @property
    def parsed(self) -> ParseResult:
        """Get the parsed URL components."""
        return urlparse(self)

    @property
    def scheme(self) -> str:
        """Get the URL scheme."""
        return self.parsed.scheme

    @property
    def host(self) -> str:
        """Get the URL host."""
        return self.parsed.hostname or ""

    @property
    def port(self) -> int | None:
        """Get the URL port, or `default_port` when the URL omits one."""
        port = self.parsed.port
        return self.default_port if port is None else port

    @property
    def path(self) -> str:
        """Get the URL path."""
        return self.parsed.path

    @property
    def query(self) -> str:
        """Get the URL query string."""
        return self.parsed.query

    @property
    def username(self) -> str | None:
        """Get the URL username."""
        return self.parsed.username

    @property
    def password(self) -> str | None:
        """Get the URL password (decoded from percent-encoding)."""
        if self.parsed.password:
            return unquote(self.parsed.password)
        return None


class HttpUrl(BaseDsn):
    """A URL type that validates HTTP/HTTPS URLs.

    Validates that the URL has a valid format and uses http or https scheme.
    Works like a string but provides parsed URL components as properties.

    When to use:
        - For API endpoint URLs
        - For web service URLs
        - When you need to access URL components (host, port, path)

    Allowed schemes: `http`, `https`
    Default port: None (uses port from URL or protocol default)

    Example:
        ```python
        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()
            # Environment: API_URL=https://api.example.com/v1

        config = Config.load()
        print(config.api_url)       # https://api.example.com/v1
        print(config.api_url.host)  # api.example.com
        print(config.api_url.port)  # None (no explicit port)
        print(config.api_url.path)  # /v1
        ```

    See Also:
        - [`BaseDsn`][dotenvmodel.types.BaseDsn]: Base class with all properties.
        - [`PostgresDsn`][dotenvmodel.types.PostgresDsn]: For PostgreSQL DSNs.
        - [`RedisDsn`][dotenvmodel.types.RedisDsn]: For Redis DSNs.
    """

    allowed_schemes = ("http", "https")


class PostgresDsn(BaseDsn):
    """A DSN type for PostgreSQL database URLs.

    Validates that the URL follows PostgreSQL connection string format.
    Accepts both `postgresql://` and `postgres://` schemes.
    Default port is 5432 if not specified in the URL.

    When to use:
        - For PostgreSQL connection strings
        - When you need to extract database name, username, or password

    Allowed schemes: `postgresql`, `postgres`
    Default port: 5432

    Additional Properties:
        database: Database name extracted from the URL path

    Example:
        ```python
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()
            # Environment: DATABASE_URL=postgresql://user:pass@localhost:5432/mydb

        config = Config.load()
        print(config.database_url.host)      # localhost
        print(config.database_url.port)      # 5432
        print(config.database_url.database)  # mydb
        print(config.database_url.username)  # user
        print(config.database_url.password)  # pass (URL-decoded)
        ```

    See Also:
        - [`BaseDsn`][dotenvmodel.types.BaseDsn]: Base class with all properties.
        - [`HttpUrl`][dotenvmodel.types.HttpUrl]: For HTTP/HTTPS URLs.
    """

    allowed_schemes = ("postgresql", "postgres")
    default_port = 5432

    @property
    def database(self) -> str:
        """Get the database name from the path."""
        return self.path.lstrip("/") if self.path else ""


class RedisDsn(BaseDsn):
    """A DSN type for Redis URLs.

    Validates that the URL follows Redis connection string format.
    Accepts both `redis://` and `rediss://` (SSL) schemes.
    Default port is 6379 if not specified in the URL.

    When to use:
        - For Redis connection strings
        - When you need to extract the database number

    Allowed schemes: `redis`, `rediss` (SSL)
    Default port: 6379

    Additional Properties:
        database: Redis database number extracted from the URL path (default 0)

    Example:
        ```python
        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()
            # Environment: REDIS_URL=redis://localhost:6379/0

        config = Config.load()
        print(config.redis_url.host)      # localhost
        print(config.redis_url.port)      # 6379
        print(config.redis_url.database)  # 0
        ```

    See Also:
        - [`BaseDsn`][dotenvmodel.types.BaseDsn]: Base class with all properties.
        - [`PostgresDsn`][dotenvmodel.types.PostgresDsn]: For PostgreSQL DSNs.
    """

    allowed_schemes = ("redis", "rediss")
    default_port = 6379

    @property
    def database(self) -> int:
        """Get the Redis database number from the path."""
        if self.path and self.path != "/":
            try:
                return int(self.path.lstrip("/"))
            except ValueError:
                return 0
        return 0


def is_sensitive_type(tp: TypeForm[Any]) -> bool:
    """True when the (Optional-unwrapped) declared type holds a sensitive value.

    A field is sensitive when its ``Optional``/``Union``-unwrapped type is
    ``SecretStr`` or a ``BaseDsn`` subclass (e.g. ``HttpUrl``, ``PostgresDsn``,
    ``RedisDsn``). Masking decisions in ``config.py`` use this on the declared
    type rather than ``isinstance(value, ...)`` so a default-path value that
    has not yet been wrapped cannot bypass redaction.

    Args:
        tp: The field's type annotation

    Returns:
        True if the field is declared as a sensitive type
    """
    from dotenvmodel.coercion import unwrap_optional

    unwrapped = unwrap_optional(tp)
    return inspect.isclass(unwrapped) and issubclass(unwrapped, (SecretStr, BaseDsn))


def is_sensitive_value(value: Any) -> bool:
    """True when ``value`` is a ``SecretStr`` or ``BaseDsn`` instance.

    Such values mask themselves in ``repr`` (``SecretStr`` shows
    ``**********``; ``BaseDsn`` redacts any URL password), so they are safe to
    embed directly in error messages.
    """
    return isinstance(value, (SecretStr, BaseDsn))


if TYPE_CHECKING:
    # For type checkers: Json[T] is an alias for T, so config.field has type T
    type Json[T] = T
else:
    # At runtime: Json is a class that supports __class_getitem__ for coercion

    class _JsonMeta(type):
        """Metaclass for Json to properly handle type annotations."""

        def __getitem__(cls, item: type) -> type:
            """Support generic type syntax Json[T].

            At runtime, this returns a class with __inner_type__ for coercion.
            """
            # Create a new class that remembers the inner type for runtime coercion
            new_cls: type = type(f"Json[{item}]", (cls,), {"__inner_type__": item})
            return new_cls

    class Json(metaclass=_JsonMeta):
        """A type for parsing JSON strings into Python objects.

        Use this for complex configuration that needs to be passed as JSON.
        The inner type parameter is used for documentation and basic type validation.

        When to use:
            - For feature flags stored as JSON objects
            - For lists of complex values
            - When a config value is naturally a JSON structure

        When NOT to use:
            - For simple values (use str, int, bool, etc.)
            - For comma-separated lists (use `list[str]` with separator)

        Type Validation:
            - `Json[dict]` and `Json[dict[K, V]]` validate that the parsed
              result is a dict (element types are not checked)
            - `Json[list]` and `Json[list[T]]` validate that the parsed result
              is a list (element types are not checked)
            - Bare `Json`, `Json[Any]`, and other inner types accept any valid
              JSON value without shape validation

        Example:
            ```python
            from typing import Any


            class Config(DotEnvConfig):
                # JSON object
                feature_flags: Json[dict[str, bool]] = Field()
                # Environment: FEATURE_FLAGS={"new_ui": true, "beta_api": false}

                # JSON array
                allowed_roles: Json[list[str]] = Field()
                # Environment: ALLOWED_ROLES=["admin", "user", "guest"]

                # JSON without shape validation
                raw_config: Json[Any] = Field()
                # Environment: RAW_CONFIG={"nested": {"value": 42}}

            config = Config.load()
            assert config.feature_flags == {"new_ui": True, "beta_api": False}
            assert config.allowed_roles == ["admin", "user", "guest"]
            assert config.raw_config == {"nested": {"value": 42}}
            ```

        See Also:
            - [`Field`][dotenvmodel.fields.Field]: For defining Json fields.
        """

        pass


_NOT_JSON = object()


def _json_inner_type(field_type: object) -> Any:
    """Return the inner type of a runtime ``Json`` or ``Json[T]`` annotation, or ``_NOT_JSON``.

    Bare ``Json`` returns ``None`` (unvalidated JSON). ``_JsonMeta.__getitem__``
    creates a class named ``Json[T]`` carrying the inner type in
    ``__inner_type__``. A distinct sentinel keeps bare ``Json`` and ``Json[None]``
    distinguishable from non-Json annotations. Coercion and describe rendering
    share this detection so they agree on which annotations are Json-typed and
    what they parse to.
    """
    if field_type is Json:
        return None
    if isinstance(field_type, type) and field_type.__name__.startswith("Json["):
        return getattr(field_type, "__inner_type__", None)
    return _NOT_JSON


# A plain seconds value: optional sign, digits with an optional fraction,
# optional scientific-notation exponent.
_SECONDS = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")

# One "<amount><unit>" component of a human-readable duration ("1h", "-30m",
# "500ms"). "ms" precedes "s"/"m" so the alternation picks the two-letter unit.
_DURATION_TOKEN = re.compile(
    r"(?P<amount>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?P<unit>ms|s|m|h|d|w)",
    re.IGNORECASE,
)

_UNIT_SECONDS = {
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
    "w": 604800.0,
}


def _invalid_timedelta(value: str) -> ValueError:
    """Build the error for a duration string that does not fully parse."""
    return ValueError(
        f"Invalid timedelta format: {value}. "
        "Expected format like '90' (seconds), '1h30m', '-30m', '2d', etc."
    )


def _duration_seconds(text: str, original: str) -> float:
    """Sum the seconds in a stripped duration string.

    The whole string must be consumed: either one plain number, or a sequence
    of ``<amount><unit>`` components optionally separated by whitespace.
    Trailing or embedded non-duration characters are rejected instead of
    silently dropped (``"1hour"`` must not parse as one hour).
    """
    if _SECONDS.fullmatch(text):
        return float(text)

    if not text:
        raise _invalid_timedelta(original)

    total = 0.0
    pos = 0
    length = len(text)
    while pos < length:
        match = _DURATION_TOKEN.match(text, pos)
        if match is None:
            raise _invalid_timedelta(original)
        amount = float(match["amount"])
        unit = match["unit"].lower()
        # Division preserves the established half-microsecond rounding;
        # multiplying by 0.001 can move the result across a rounding boundary.
        total += amount / 1000 if unit == "ms" else amount * _UNIT_SECONDS[unit]
        pos = match.end()
        while pos < length and text[pos].isspace():
            pos += 1
    return total


def parse_timedelta(value: str) -> timedelta:
    """Parse a human-readable duration string into a timedelta.

    When to use:
        - Called automatically when a field is typed as `timedelta`
        - Can be called directly for parsing durations outside of config

    Supports formats like:
        - Plain seconds: "90", "1.5", "1e2" (scientific notation)
        - With units: "1h30m", "1h 30m", "90s", "1.5h", "2d"
        - Combined: "1d2h30m", "1d 2h 30m"

    Units (case-insensitive):
        - ms: milliseconds
        - s: seconds
        - m: minutes
        - h: hours
        - d: days
        - w: weeks

    The entire string must be a valid duration (surrounding whitespace and
    whitespace between components are allowed); trailing or embedded
    non-duration characters such as "1hour" are rejected.

    Args:
        value: Duration string (e.g., "90", "1h30m", "2d")

    Returns:
        timedelta object representing the parsed duration

    Raises:
        ValueError: If the format is invalid or the duration is out of range

    Example:
        >>> parse_timedelta("90")
        timedelta(seconds=90)
        >>> parse_timedelta("1h30m")
        timedelta(seconds=5400)
        >>> parse_timedelta("2d")
        timedelta(days=2)
        >>> parse_timedelta("500ms")
        timedelta(milliseconds=500)

    See Also:
        - [`coerce_timedelta`][dotenvmodel.types.coerce_timedelta]: Wrapper that raises
          `TypeCoercionError` instead of `ValueError`.
    """
    total_seconds = _duration_seconds(value.strip(), value)
    try:
        return timedelta(seconds=total_seconds)
    except (OverflowError, ValueError) as e:
        # timedelta stores whole days/microseconds, so a huge value — or a
        # non-finite total such as cancelling infinite components — cannot be
        # represented. Surface it as the ValueError contract of this function
        # instead of a raw OverflowError (or an opaque "cannot convert float
        # NaN to integer").
        raise ValueError(f"Duration out of range: {value}") from e


def coerce_datetime(value: str, field_name: str, env_var_name: str) -> datetime:
    """Coerce a string to datetime using ISO 8601 format.

    When to use:
        - Called automatically when a field is typed as `datetime`
        - Can be called directly for parsing outside of config

    Args:
        value: ISO 8601 datetime string
        field_name: Field name for error messages
        env_var_name: Environment variable name for error messages

    Returns:
        datetime object

    Raises:
        TypeCoercionError: If parsing fails
    """
    try:
        return datetime.fromisoformat(value)
    except ValueError as e:
        raise TypeCoercionError(
            field_name=field_name,
            value=value,
            error_msg=f"Invalid datetime format. Expected ISO 8601 format (e.g., '2025-01-15T10:30:00'). Error: {e}",
            field_type=datetime,
            env_var_name=env_var_name,
        ) from e


def coerce_timedelta(value: str, field_name: str, env_var_name: str) -> timedelta:
    """Coerce a string to timedelta.

    When to use:
        - Called automatically when a field is typed as `timedelta`
        - Can be called directly for parsing outside of config

    Supports:
        - Plain seconds: "90", "1.5", "1e2" (scientific notation)
        - Human-readable: "1h30m", "90s", "2d"

    Args:
        value: Duration string
        field_name: Field name for error messages
        env_var_name: Environment variable name for error messages

    Returns:
        timedelta object

    Raises:
        TypeCoercionError: If parsing fails
    """
    try:
        return parse_timedelta(value)
    except ValueError as e:
        raise TypeCoercionError(
            field_name=field_name,
            value=value,
            error_msg=str(e),
            field_type=timedelta,
            env_var_name=env_var_name,
        ) from e


def coerce_uuid(value: str, field_name: str, env_var_name: str) -> UUID:
    """Coerce a string to UUID.

    When to use:
        - Called automatically when a field is typed as `UUID`
        - Can be called directly for parsing outside of config

    Args:
        value: UUID string (with or without hyphens)
        field_name: Field name for error messages
        env_var_name: Environment variable name for error messages

    Returns:
        UUID object

    Raises:
        TypeCoercionError: If parsing fails
    """
    try:
        return UUID(value)
    except ValueError as e:
        raise TypeCoercionError(
            field_name=field_name,
            value=value,
            error_msg=f"Invalid UUID format. Error: {e}",
            field_type=UUID,
            env_var_name=env_var_name,
        ) from e


def coerce_decimal(value: str, field_name: str, env_var_name: str) -> Decimal:
    """Coerce a string to Decimal.

    When to use:
        - Called automatically when a field is typed as `Decimal`
        - Can be called directly for parsing outside of config

    Args:
        value: Numeric string
        field_name: Field name for error messages
        env_var_name: Environment variable name for error messages

    Returns:
        Decimal object

    Raises:
        TypeCoercionError: If parsing fails
    """
    try:
        return Decimal(value)
    except (ValueError, InvalidOperation) as e:
        raise TypeCoercionError(
            field_name=field_name,
            value=value,
            error_msg=f"Invalid decimal format. Error: {e}",
            field_type=Decimal,
            env_var_name=env_var_name,
        ) from e


def coerce_json[T](
    value: str, field_name: str, env_var_name: str, expected_type: type[T] | None = None
) -> T:
    """Parse JSON string and optionally validate against expected type.

    When to use:
        - Called automatically when a field is typed as `Json[T]`
        - Can be called directly for parsing JSON outside of config

    Args:
        value: JSON string
        field_name: Field name for error messages
        env_var_name: Environment variable name for error messages
        expected_type: Optional type to validate against

    Returns:
        Parsed JSON object

    Raises:
        TypeCoercionError: If parsing fails or type doesn't match
    """
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as e:
        raise TypeCoercionError(
            field_name=field_name,
            value=value,
            error_msg=f"Invalid JSON format. Error: {e}",
            field_type=expected_type or dict,
            env_var_name=env_var_name,
        ) from e

    # Basic shape validation if expected_type provided. A parameterized inner
    # type (Json[dict[str, bool]], Json[list[str]]) is a generic alias, so
    # normalize to its origin before comparing; element types stay unchecked.
    if expected_type is not None:
        shape = get_origin(expected_type) or expected_type
        if shape is dict and not isinstance(parsed, dict):
            raise TypeCoercionError(
                field_name=field_name,
                value=value,
                error_msg=f"Expected JSON object (dict), got {type(parsed).__name__}",
                field_type=dict,
                env_var_name=env_var_name,
            )
        elif shape is list and not isinstance(parsed, list):
            raise TypeCoercionError(
                field_name=field_name,
                value=value,
                error_msg=f"Expected JSON array (list), got {type(parsed).__name__}",
                field_type=list,
                env_var_name=env_var_name,
            )

    return parsed  # type: ignore[return-value]
