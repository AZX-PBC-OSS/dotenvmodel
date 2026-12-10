"""Special types for dotenvmodel."""

import inspect
import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Self, get_origin, override
from urllib.parse import ParseResult, unquote, urlparse
from uuid import UUID

from typing_extensions import TypeForm

from dotenvmodel._constants import SENSITIVE_MASK
from dotenvmodel._redaction import redact_url_password
from dotenvmodel.exceptions import TypeCoercionError

# Fixed URL-validation messages. They carry no part of the rejected value, so a
# credential pasted into a DSN cannot surface through a construction error.
_MISSING_HOST = "URL must have a host"
_INVALID_PORT = "URL contains an invalid port; expected an integer from 0 to 65535"
_MALFORMED_URL = "URL is malformed"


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


def _parse_url_or_none(value: str) -> ParseResult | None:
    """Return `urlparse(value)`, or `None` when it rejects the value.

    Catching the `ValueError` here keeps the caller's `raise` outside an
    `except` block, so the reported error never chains the original message —
    which can quote the raw netloc, password included.
    """
    try:
        return urlparse(value)
    except ValueError:
        return None


def _split_scheme_authority(value: str) -> tuple[str, str, str] | None:
    """Split a `scheme://authority` URL into scheme, authority, and tail.

    The authority boundary mirrors `urllib.parse` (it ends at the first `/`,
    `?`, or `#`; `;` is data), but the text is unmodified, so the characters
    `urlparse` silently strips (tab, CR, LF) are still visible. Returns `None`
    when the value has no `://`.
    """
    scheme, separator, rest = value.partition("://")
    if not separator:
        return None
    for index, char in enumerate(rest):
        if char in "/?#":
            return scheme, rest[:index], rest[index:]
    return scheme, rest, ""


def _authority_has_control_characters(value: str) -> bool:
    """True when a `scheme://` URL's authority contains a C0 control character.

    `urlparse` drops tab, CR, and LF from the whole URL before splitting, so
    such a character disappears from `netloc` while still sitting in the raw
    string handed to a database driver. Rejecting it keeps validation and
    driver input in agreement.
    """
    split = _split_scheme_authority(value)
    return split is not None and any(ord(char) < 0x20 for char in split[1])


class BaseDsn(str):
    """Base class for DSN (Data Source Name) types.

    This base class provides common URL validation and parsing functionality
    that can be extended by specific DSN types. You typically don't use this
    directly — use `HttpUrl`, `PostgresDsn`, or `RedisDsn` instead.

    When to subclass:
        - When you need a custom DSN type with specific scheme validation
        - When you need parsed URL components as properties

    Subclasses can override two protected classmethod hooks:
        - `_parse_url`: turn the raw string into a `ParseResult` (default:
          `urllib.parse.urlparse`)
        - `_validate_authority`: validate the parsed authority (default: one
          host when `require_host` is true, no host lists, and a valid port)

    Class Attributes:
        allowed_schemes: Tuple of allowed URL schemes (e.g., ("http", "https"))
        require_host: Whether the URL must have a host/netloc component (default True)
        default_port: Default port number when not specified in the URL

    Properties:
        parsed: The `urllib.parse.ParseResult` for the URL
        scheme: URL scheme (e.g., "https")
        host: URL hostname (the primary host for a multi-host `PostgresDsn`)
        port: URL port number (or `default_port` if not specified; the primary
            endpoint's port for a multi-host `PostgresDsn`)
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
        parsed = cls._parse_url(value)

        # Check for scheme
        if not parsed.scheme:
            schemes_str = " or ".join(cls.allowed_schemes)
            raise ValueError(f"URL must have a scheme ({schemes_str})")

        # Validate scheme
        if cls.allowed_schemes and parsed.scheme not in cls.allowed_schemes:
            schemes_str = " or ".join(cls.allowed_schemes)
            raise ValueError(f"URL scheme must be {schemes_str}, got: {parsed.scheme}")

        cls._validate_authority(parsed)

        return str.__new__(cls, value)

    @classmethod
    def _parse_url(cls, value: str) -> ParseResult:
        """Parse `value` into a `ParseResult`, rejecting malformed URLs.

        The default uses `urllib.parse.urlparse` and additionally rejects C0
        control characters in the raw authority, which `urlparse` may otherwise
        strip. A subclass that supports extra authority syntax overrides this.
        A parse failure is reported with a fixed message raised outside any `except`
        block, so `__cause__`/`__context__` stay empty and the raw netloc text
        CPython may quote (which can include a password) never reaches the
        caller.
        """
        parsed = _parse_url_or_none(value)
        if parsed is None or _authority_has_control_characters(value):
            raise ValueError(_MALFORMED_URL)
        return parsed

    @classmethod
    def _validate_authority(cls, parsed: ParseResult) -> None:
        """Validate the authority of a single-host URL.

        Rejects an empty hostname (`http://user:pass@/`, `redis://:6379/0`), a
        comma-separated host list, and a port that is not an integer in
        0-65535. Commas remain legal in the userinfo, so
        `http://u,1:p,w@example.com/path` is still accepted.
        """
        if cls.require_host and not parsed.hostname:
            raise ValueError(_MISSING_HOST)

        hostlist = parsed.netloc.rpartition("@")[2]
        if "," in hostlist:
            raise ValueError(_MALFORMED_URL)

        # urlparse validates the port lazily through `.port`, whose ValueError
        # can quote the text occupying the port position. Raise a fixed message
        # outside the except so no quoted text rides along.
        invalid_port = False
        try:
            _ = parsed.port
        except ValueError:
            invalid_port = True
        if invalid_port:
            raise ValueError(_INVALID_PORT)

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
        """Get the parsed URL components.

        Parsing goes through the same hook construction used, so a DSN form a
        subclass supports (a multi-host `PostgresDsn`, for example) parses here
        too. The result is the raw `ParseResult`: stdlib `parsed.port` is
        single-host-oriented and on a multi-host DSN can raise, return `None`,
        or report another endpoint's port; `parsed.hostname` can likewise be the
        combined host list. Use `hosts` for those endpoints.
        """
        return type(self)._parse_url(str.__str__(self))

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
    Hosts: exactly one; a comma-separated host list or an empty hostname is
        rejected at construction.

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


# The built-in PostgreSQL endpoint port and the fallback when a subclass sets
# `default_port` to None.
_POSTGRES_DEFAULT_PORT = 5432


def _recover_libpq_multi_host(value: str) -> ParseResult | None:
    """Parse a libpq multi-host URL that `urllib.parse` rejects.

    CPython's bracketed-host validation accepts an IPv6 literal only as the
    whole host, so a comma-separated list that mixes IPv6 literals
    (`h1:5432,[::1]:5433`, `[::1],[2001:db8::1]`) raises "Invalid IPv6 URL"
    even though libpq accepts it. The authority is sliced by hand and re-parsed
    with a placeholder host so CPython still validates the scheme, the
    userinfo (NFKC included), and the tail; the raw authority is restored onto
    the result afterwards.

    Returns `None` when the value is not a recoverable multi-host authority, so
    the caller reports a fixed error.
    """
    split = _split_scheme_authority(value)
    if split is None:
        return None
    scheme, raw_netloc, tail = split

    # Splitting userinfo at the last ``@`` keeps a literal ``@`` or ``,`` in
    # the password with the userinfo instead of hiding it in the host list.
    userinfo, at, hostlist = raw_netloc.rpartition("@")
    if "," not in hostlist or ("[" not in hostlist and "]" not in hostlist):
        return None

    placeholder = _parse_url_or_none(f"{scheme}://{userinfo}{at}placeholder{tail}")
    if placeholder is None:
        return None
    return placeholder._replace(netloc=raw_netloc)


def _parse_postgres_hosts(
    netloc: str, default_port: int, *, require_host: bool = True
) -> tuple[tuple[str, int], ...]:
    """Resolve every endpoint in a libpq (possibly multi-host) authority.

    The single source of truth for `PostgresDsn.hosts` and for construction-time
    validation, so the two can never disagree. libpq separates endpoints with
    literal commas and each entry is a `host[:port]` with bracketed IPv6
    literals; the split happens after the last ``@`` and without unquoting, so
    ``@`` and ``,`` inside the password and percent-encoded socket hosts
    (`%2Fvar%2Frun%2Fpostgresql`) survive.

    Raises:
        ValueError: when the authority has no host (and `require_host` is true),
            an empty or whitespace entry, a malformed bracket literal, or an
            invalid port.
    """
    _, _, hostlist = netloc.rpartition("@")
    if not hostlist:
        if require_host:
            raise ValueError(_MISSING_HOST)
        return ()

    hosts: list[tuple[str, int]] = []
    for entry in hostlist.split(","):
        if not entry:
            raise ValueError(_MISSING_HOST)
        if any(char.isspace() or ord(char) < 0x20 for char in entry):
            raise ValueError(_MALFORMED_URL)
        # urlparse reads a trailing empty port as "no port" and silently falls
        # back to the default, so reject it explicitly.
        if entry.endswith(":"):
            raise ValueError(_INVALID_PORT)

        # Parsing the entry standalone re-runs stdlib's bracket and NFKC
        # validation on every host, not just the first one.
        parsed = _parse_url_or_none(f"//{entry}")
        if parsed is None:
            raise ValueError(_MALFORMED_URL)
        hostname = parsed.hostname
        if not hostname:
            raise ValueError(_MISSING_HOST)

        invalid_port = False
        port: int | None = None
        try:
            port = parsed.port
        except ValueError:
            invalid_port = True
        if invalid_port:
            raise ValueError(_INVALID_PORT)

        hosts.append((hostname, default_port if port is None else port))
    return tuple(hosts)


class PostgresDsn(BaseDsn):
    """A DSN type for PostgreSQL database URLs.

    Validates PostgreSQL connection strings, including libpq's
    comma-separated multi-host form. Accepts both `postgresql://` and
    `postgres://` schemes. Default port is 5432 for any endpoint that omits
    one.

    When to use:
        - For PostgreSQL connection strings
        - When you need to extract database name, username, or password
        - When the connection targets several hosts (failover, read replicas)

    Allowed schemes: `postgresql`, `postgres`
    Default port: 5432

    Additional Properties:
        database: Database name extracted from the URL path
        hosts: Every endpoint as an ordered tuple of `(host, port)` pairs, one
            for a single-host DSN and one per comma-separated entry otherwise
        host: The primary (first) endpoint's host
        port: The primary (first) endpoint's port

    Example:
        ```python
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()
            # Environment:
            # DATABASE_URL=postgresql://user:pass@primary:5432,replica:5432/mydb

        config = Config.load()
        print(config.database_url.hosts)     # (('primary', 5432), ('replica', 5432))
        print(config.database_url.host)      # primary
        print(config.database_url.port)      # 5432
        print(config.database_url.database)  # mydb
        print(config.database_url.username)  # user
        print(config.database_url.password)  # pass (URL-decoded)
        ```

    Note:
        `.parsed` returns the raw `urllib.parse.ParseResult`, whose `.port` is
        single-host-oriented and on a multi-host DSN can raise, return `None`,
        or report another endpoint's port. Its `.hostname` can likewise be the
        combined host list. Use `.hosts` for endpoints.

    See Also:
        - [`BaseDsn`][dotenvmodel.types.BaseDsn]: Base class with all properties.
        - [`HttpUrl`][dotenvmodel.types.HttpUrl]: For HTTP/HTTPS URLs.
    """

    allowed_schemes = ("postgresql", "postgres")
    default_port = _POSTGRES_DEFAULT_PORT

    @classmethod
    @override
    def _parse_url(cls, value: str) -> ParseResult:
        """Parse a single- or multi-host PostgreSQL URL.

        `urlparse` handles most DSNs; a multi-host list containing IPv6
        literals fails its bracketed-host check and is recovered by
        `_recover_libpq_multi_host`.
        """
        if _authority_has_control_characters(value):
            raise ValueError(_MALFORMED_URL)
        parsed = _parse_url_or_none(value)
        if parsed is not None:
            return parsed
        recovered = _recover_libpq_multi_host(value)
        if recovered is None:
            raise ValueError(_MALFORMED_URL)
        return recovered

    @classmethod
    def _effective_default_port(cls) -> int:
        """Return `default_port`, falling back to PostgreSQL's 5432 when unset."""
        return _POSTGRES_DEFAULT_PORT if cls.default_port is None else cls.default_port

    @classmethod
    @override
    def _validate_authority(cls, parsed: ParseResult) -> None:
        """Validate every endpoint in the (possibly multi-host) authority."""
        _parse_postgres_hosts(
            parsed.netloc,
            cls._effective_default_port(),
            require_host=cls.require_host,
        )

    @property
    def hosts(self) -> tuple[tuple[str, int], ...]:
        """Get every endpoint as an ordered `(host, port)` pair.

        A single-host DSN yields a 1-tuple; a multi-host DSN yields one pair per
        comma-separated entry, in URL order; a hostless subclass with
        `require_host = False` yields `()`. An entry without a port resolves to
        this DSN's `default_port`.
        """
        cls = type(self)
        return _parse_postgres_hosts(
            self.parsed.netloc,
            cls._effective_default_port(),
            require_host=cls.require_host,
        )

    @property
    @override
    def host(self) -> str:
        """Get the primary (first) endpoint's host, or `""` when hostless."""
        hosts = self.hosts
        return hosts[0][0] if hosts else ""

    @property
    @override
    def port(self) -> int:
        """Get the primary (first) endpoint's port, or `default_port` when hostless."""
        hosts = self.hosts
        return hosts[0][1] if hosts else type(self)._effective_default_port()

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
    Hosts: exactly one; a comma-separated host list or an empty hostname is
        rejected at construction.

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

# A single ISO-8601 amount: integer digits with an optional fractional part
# written with a full stop or a comma.
_ISO_AMOUNT = r"[0-9]+(?:[.,][0-9]+)?"

# The ISO-8601 duration grammar. Calendar years (`Y`) and date-position months
# (`M` before `T`) are deliberately part of the pattern so a well-formed
# "P1Y"/"P1M" reaches the actionable unrepresentable-unit error instead of the
# generic invalid-format hint. `M` after `T` is minutes. re.ASCII keeps
# non-ASCII digits and Unicode case pairs (U+017F long s matching `s`, for
# example) out of the match while re.IGNORECASE makes the designators
# case-insensitive.
_ISO_DURATION = re.compile(
    rf"""
    (?P<sign>[+-]?)
    p
    (?:(?P<years>{_ISO_AMOUNT})y)?
    (?:(?P<months>{_ISO_AMOUNT})m)?
    (?:(?P<weeks>{_ISO_AMOUNT})w)?
    (?:(?P<days>{_ISO_AMOUNT})d)?
    (?:
        (?P<time_separator>t)
        (?:(?P<hours>{_ISO_AMOUNT})h)?
        (?:(?P<minutes>{_ISO_AMOUNT})m)?
        (?:(?P<seconds>{_ISO_AMOUNT})s)?
    )?
    """,
    re.ASCII | re.IGNORECASE | re.VERBOSE,
)

# Only P-designated input enters the ISO path, keeping the legacy grammar
# (plain seconds, scientific notation, "1h30m", ...) on its existing path.
_ISO_DURATION_PREFIX = re.compile(r"[+-]?[Pp]")

_ISO_DURATION_UNITS = ("weeks", "days", "hours", "minutes", "seconds")
_ISO_DURATION_TIME_UNITS = ("hours", "minutes", "seconds")


def _invalid_timedelta(value: str) -> ValueError:
    """Build the error for a duration string that does not fully parse."""
    return ValueError(
        f"Invalid timedelta format: {value}. "
        "Expected format like '90' (seconds), '1h30m', '-30m', '2d', "
        "or an ISO-8601 duration such as 'PT5S' or 'P1DT2H'."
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


def _has_iso_fraction(amount: str) -> bool:
    """Return whether an ISO-8601 amount carries a fractional part."""
    return "." in amount or "," in amount


def _iso_component_value(amount: str | None) -> int | float:
    """Convert one ISO-8601 amount, treating an absent component as zero.

    Whole amounts stay ``int`` so very large day or week counts keep their
    exact value instead of being rounded through a float.
    """
    if amount is None:
        return 0
    if _has_iso_fraction(amount):
        return float(amount.replace(",", "."))
    return int(amount)


def _iso_calendar_unit_error(value: str) -> ValueError:
    """Build the actionable error for an ISO-8601 duration timedelta cannot hold."""
    return ValueError(
        f"Invalid timedelta format: {value}. ISO-8601 years ('Y') and calendar months "
        "(date 'M') cannot be represented by timedelta; use days or weeks instead "
        "('P30D', 'P2W') and put sub-day units after 'T' ('PT30M' is 30 minutes)."
    )


def _parse_iso_duration(text: str, original: str) -> timedelta:
    """Parse a stripped ISO-8601 duration string.

    ``text`` starts with an optional sign and a ``P`` designator; anything that
    is not the exact duration grammar is rejected rather than partially
    consumed, including empty designators (``P``, ``PT``), a dangling ``T``,
    fractions on non-final components, and non-ASCII input.
    """
    match = _ISO_DURATION.fullmatch(text)
    if match is None:
        raise _invalid_timedelta(original)
    if match["years"] is not None or match["months"] is not None:
        raise _iso_calendar_unit_error(original)

    components = [
        (name, amount) for name in _ISO_DURATION_UNITS if (amount := match[name]) is not None
    ]
    if not components:
        raise _invalid_timedelta(original)
    if match["time_separator"] is not None and all(
        match[name] is None for name in _ISO_DURATION_TIME_UNITS
    ):
        raise _invalid_timedelta(original)
    # A decimal fraction describes a remainder, so it only makes sense on the
    # final (lowest-order) component: "PT0.5S" is valid, "PT1.5H30M" is not.
    if any(_has_iso_fraction(amount) for _, amount in components[:-1]):
        raise _invalid_timedelta(original)

    try:
        duration = timedelta(
            weeks=_iso_component_value(match["weeks"]),
            days=_iso_component_value(match["days"]),
            hours=_iso_component_value(match["hours"]),
            minutes=_iso_component_value(match["minutes"]),
            seconds=_iso_component_value(match["seconds"]),
        )
        return -duration if match["sign"] == "-" else duration
    except (OverflowError, ValueError) as e:
        # An enormous component, or negating a duration at the very edge of the
        # representable range, must surface as this function's documented
        # ValueError rather than a raw OverflowError.
        raise ValueError(f"Duration out of range: {original}") from e


def parse_timedelta(value: str) -> timedelta:
    """Parse a human-readable or ISO-8601 duration string into a timedelta.

    When to use:
        - Called automatically when a field is typed as `timedelta`
        - Can be called directly for parsing durations outside of config

    Supports formats like:
        - Plain seconds: "90", "1.5", "1e2" (scientific notation)
        - With units: "1h30m", "1h 30m", "90s", "1.5h", "2d"
        - Combined: "1d2h30m", "1d 2h 30m"
        - ISO-8601: "PT5S", "PT24H", "P120D", "P2W", "P1DT2H", "-PT30M"

    Units (case-insensitive):
        - ms: milliseconds
        - s: seconds
        - m: minutes
        - h: hours
        - d: days
        - w: weeks

    ISO-8601 durations accept weeks, days, and time components in canonical
    order (`P1W2DT3H4M5S`; combining weeks with days/time follows ISO 8601-2),
    an optional leading `+`/`-`, and a decimal `.` or `,` on the final present
    component (`PT0.5S`, `P1DT2.5H`). Calendar years (`Y`) and date-position
    months (`M` before `T`) are rejected because a `timedelta` cannot represent
    them; minutes after `T` (`PT1M`) are accepted.

    The entire string must be a valid duration (surrounding whitespace and,
    for the human-readable form, whitespace between components are allowed);
    trailing or embedded non-duration characters such as "1hour" are rejected.

    Args:
        value: Duration string (e.g., "90", "1h30m", "PT5S")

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
        >>> parse_timedelta("PT5S")
        timedelta(seconds=5)

    See Also:
        - [`coerce_timedelta`][dotenvmodel.types.coerce_timedelta]: Wrapper that raises
          `TypeCoercionError` instead of `ValueError`.
    """
    text = value.strip()
    if _ISO_DURATION_PREFIX.match(text):
        return _parse_iso_duration(text, original=value)

    total_seconds = _duration_seconds(text, value)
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
        - ISO-8601: "PT5S", "P1DT2H", "-PT30M" (see
          [`parse_timedelta`][dotenvmodel.types.parse_timedelta] for the full grammar)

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
