"""Special types for dotenvmodel."""

import inspect
import ipaddress
import json
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from itertools import zip_longest
from types import MappingProxyType, UnionType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    ForwardRef,
    Literal,
    Self,
    Union,
    cast,
    get_args,
    get_origin,
    override,
)
from urllib.parse import ParseResult, parse_qs, unquote, urlparse
from uuid import UUID

from typing_extensions import TypeForm

from dotenvmodel._constants import SENSITIVE_MASK
from dotenvmodel._redaction import redact_url_password
from dotenvmodel._typing import (
    _is_runtime_json,
    resolve_type_aliases,
    unwrap_optional,
    unwrap_type_alias,
)
from dotenvmodel.exceptions import (
    TypeAliasResolutionError,
    TypeCoercionError,
    _raise_without_context,
)

# Fixed URL-validation messages. They carry no part of the rejected value, so a
# credential pasted into a DSN cannot surface through a construction error.
_MISSING_HOST = "URL must have a host"
_INVALID_PORT = "URL contains an invalid port; expected an integer from 0 to 65535"
_MALFORMED_URL = "URL is malformed"
_EMPTY_HOST_ENTRY = "URL contains an empty host entry"
_HOST_HOSTADDR_COUNT_MISMATCH = "URL host and hostaddr parameter counts must match"
_HOST_PORT_COUNT_MISMATCH = "URL port count must be 1 or match the number of hosts"


def _is_blank_string(value: str) -> bool:
    """True when *value* is empty or contains only Unicode whitespace.

    The single definition of "blank" shared by `SecretStr.is_blank()` and
    `reject_blank` validation, so a secret's own answer and the loader's
    answer can never drift. `str.isspace()` matches the same Unicode
    whitespace `str.strip()` removes (U+00A0 NO-BREAK SPACE is whitespace;
    U+200B ZERO WIDTH SPACE is not), and testing it directly avoids
    allocating a stripped copy of the value.

    Args:
        value: The string to inspect.

    Returns:
        True for the empty string and for a value made only of whitespace.
    """
    return not value or value.isspace()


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
        - `is_blank()` reports emptiness or whitespace without exposing plaintext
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

    def is_blank(self) -> bool:
        """Return True when the secret is empty or contains only whitespace.

        Whitespace here means Unicode whitespace, matching ``str.isspace()``
        and ``str.strip()``: a value of only spaces, tabs, newlines, or code
        points such as U+00A0 NO-BREAK SPACE is blank, while U+200B ZERO
        WIDTH SPACE is not whitespace and so is not blank.

        Use this for blank-secret guards instead of calling
        ``get_secret_value()`` and unwrapping the plaintext into a local
        variable. Truthiness is a different question: an all-whitespace
        secret is truthy (it is non-empty) but blank, so ``bool(secret)``
        alone cannot tell you whether a secret is usable.
        """
        return _is_blank_string(self.__secret)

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
        _raise_without_context(
            TypeError(
                "SecretStr cannot be pickled for security reasons. "
                "Extract the secret value with get_secret_value() before pickling if needed."
            )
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

    def __bool__(self) -> bool:
        """Return True when the secret is non-empty, matching plain-string truthiness.

        Note this says nothing about blankness: ``SecretStr("   ")`` is
        truthy. Use `is_blank` when whitespace-only values should count as
        missing.
        """
        return bool(self.__secret)

    def __len__(self) -> int:
        return len(self.__secret)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, SecretStr):
            return self.__secret == other.__secret
        return False

    def __hash__(self) -> int:
        return hash(self.__secret)

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type: Any, handler: Any) -> Any:
        """Describe this type to Pydantic v2 without making Pydantic a dependency.

        The builder is imported inside the hook, which Pydantic calls only while
        assembling a model schema, so importing ``dotenvmodel`` never imports
        ``pydantic`` or ``pydantic_core``.
        """
        from dotenvmodel._pydantic import secret_str_core_schema

        return secret_str_core_schema(cls)

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: Any, handler: Any) -> Any:
        """Describe the JSON Schema of a ``SecretStr`` field: a write-only password."""
        from dotenvmodel._pydantic import secret_str_json_schema

        return secret_str_json_schema()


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
    `?`, or `#`; `;` is data). Returns `None` when the value has no `://`.
    """
    scheme, separator, rest = value.partition("://")
    if not separator:
        return None
    for index, char in enumerate(rest):
        if char in "/?#":
            return scheme, rest[:index], rest[index:]
    return scheme, rest, ""


def _extract_malformed_scheme(value: str) -> str | None:
    """Return a scheme-position token before `://` when `urlparse` left `scheme` empty.

    Only returns a non-empty prefix containing no URI delimiters (`:`, `/`, `?`,
    `#`, `@`), so a scheme-less URL whose userinfo, path, query, or fragment
    later contains `://` (for example `db_user:secret@host/db?next=https://...`)
    is never mistaken for a scheme or echoed in a diagnostic.
    """
    split = _split_scheme_authority(value)
    if split is None:
        return None
    raw_scheme = split[0]
    if not raw_scheme or any(char in ":/?#@" for char in raw_scheme):
        return None
    return raw_scheme.lower()


def _has_unsafe_url_characters(value: str) -> bool:
    """True when `value` has surrounding whitespace or an ASCII control character.

    `urlparse` drops tab, CR, and LF anywhere in a URL and strips leading C0
    and space characters before splitting, while `BaseDsn` keeps the raw string
    verbatim for the HTTP client or database driver. Rejecting surrounding
    whitespace (ASCII or Unicode) and ASCII C0/DEL control characters
    (`< 0x20` or `0x7F`) before parsing keeps validation and client input in
    agreement. The empty string is not unsafe, so it keeps the existing
    missing-scheme error.
    """
    if not value:
        return False
    return (
        value[0].isspace()
        or value[-1].isspace()
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
    )


class BaseDsn(str):
    """Base class for DSN (Data Source Name) types.

    This base class provides common URL validation and parsing functionality
    that can be extended by specific DSN types. You typically don't use this
    directly — use `HttpUrl`, `PostgresDsn`, or `RedisDsn` instead.

    When to subclass:
        - When you need a custom DSN type with specific scheme validation
        - When you need parsed URL components as properties

    Subclasses can override four protected classmethod hooks:
        - `_parse_url`: turn the raw string into a `ParseResult` (default:
          `urllib.parse.urlparse`)
        - `_is_allowed_scheme`: decide whether a parsed scheme is accepted
          (default: membership in `allowed_schemes`)
        - `_validate_scheme`: reject a scheme the type does not accept (default:
          an `allowed_schemes` message); override together with
          `_is_allowed_scheme` to name any extra accepted scheme forms
        - `_validate_authority`: validate the parsed authority (default: one
          host when `require_host` is true, no host lists, and a valid port)

    A subclass keeps the built-in validation and its credential-free
    `ValueError` diagnostics when it inherits a single built-in family's
    construction, parsing, and validation hooks unchanged (under the plain
    `type` metaclass) and sets its declarative class attributes with valid
    plain shapes: an exact `tuple` of canonical lowercase RFC 3986 scheme names
    (`[a-z][a-z0-9+.-]*`) for `allowed_schemes`, a real `bool` for
    `require_host`, `int | None` for `default_port`, and (for `PostgresDsn`) a
    real `bool` for `allow_driver`. A subclass that overrides a construction,
    parsing, or validation hook, carries a custom metaclass, combines built-in
    families, or sets a knob outside those plain shapes falls back to a generic
    `Invalid <Type> value` diagnostic in config loading and Pydantic
    validation, so custom exception prose never quotes a credential-bearing
    value. On `PostgresDsn`, setting a non-`bool` `allow_driver` in the class
    body raises `TypeError` at class definition, while mutating it afterward
    fails closed with the generic diagnostic.

    Every DSN type rejects surrounding whitespace (ASCII or Unicode) and
    ASCII C0/DEL control characters (`< 0x20` or `0x7F`) anywhere in the raw
    value before parsing, because `urllib.parse` silently strips some of them
    while the raw string stays visible to an HTTP client or database driver. A
    `scheme://` authority also rejects whitespace in its host and port
    segment; spaces inside userinfo (such as a password) remain accepted.

    Class Attributes:
        allowed_schemes: Tuple of allowed URL schemes (e.g., ("http", "https")),
            declared `ClassVar[tuple[str, ...]]`. A subclass may override it
            either as a plain assignment or with the same annotation.
        require_host: Whether the URL must have a host/netloc component
            (default True), declared `ClassVar[bool]`.
        default_port: Default port number when not specified in the URL,
            declared `ClassVar[int | None]` so a `default_port = None`
            override stays type-safe.

    These knobs are class-level configuration rather than per-instance state.
    The built-in subclasses repeat the exact parent `ClassVar[...]` annotation
    on the knobs they override.

    Properties:
        parsed: The `urllib.parse.ParseResult` for the URL. `parsed.params`
            holds the last path segment's `;`-separated parameters for schemes
            stdlib treats as parameterized (`http`, `https`, and the other
            members of `urllib.parse.uses_params`); for other schemes it is
            `""` and `parsed.path` keeps the `;`.
        scheme: URL scheme (e.g., "https")
        host: URL hostname (the primary host for a multi-host `PostgresDsn`)
        port: URL port number (or `default_port` if not specified; the primary
            endpoint's port for a multi-host `PostgresDsn`)
        path: URL path
        params: The last path segment's `;`-separated parameters, without the
            leading `;` (`""` for schemes outside `urllib.parse.uses_params`)
        query: URL query string
        fragment: Raw URL fragment, without the leading `#`
        query_params: Parsed query parameters as an immutable mapping of
            repeated values
        username: URL username, URL-decoded (or None; an explicitly empty
            username, e.g. `:@host`, is `""` rather than None)
        password: URL password, URL-decoded (or None; an explicitly empty
            password, e.g. `user:@host`, is `""` rather than None)

    See Also:
        - [`HttpUrl`][dotenvmodel.types.HttpUrl]: For HTTP/HTTPS URLs.
        - [`PostgresDsn`][dotenvmodel.types.PostgresDsn]: For PostgreSQL DSNs.
        - [`RedisDsn`][dotenvmodel.types.RedisDsn]: For Redis DSNs.
    """

    # Class attributes that subclasses should override
    allowed_schemes: ClassVar[tuple[str, ...]] = ()
    require_host: ClassVar[bool] = True
    default_port: ClassVar[int | None] = None

    def __new__(cls, value: str) -> Self:
        """Validate and create DSN instance."""
        parsed = cls._parse_url(value)

        # Check for scheme
        if not parsed.scheme:
            malformed_scheme = _extract_malformed_scheme(value)
            if malformed_scheme is not None:
                cls._validate_scheme(malformed_scheme)
                # Bare BaseDsn (empty allowed_schemes) or a permissive subclass
                # cannot accept a scheme token that urllib.parse rejected.
                raise ValueError(f"Invalid URL scheme: {malformed_scheme}")
            schemes_str = " or ".join(cls.allowed_schemes)
            expected = f" ({schemes_str})" if schemes_str else ""
            raise ValueError(f"URL must have a scheme{expected}")

        cls._validate_scheme(parsed.scheme)
        cls._validate_authority(parsed)

        return str.__new__(cls, value)

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type: Any, handler: Any) -> Any:
        """Describe this DSN type to Pydantic v2 without a runtime dependency.

        The builder is imported inside the hook, which Pydantic calls only while
        assembling a model schema, so importing ``dotenvmodel`` never imports
        ``pydantic`` or ``pydantic_core``.
        """
        from dotenvmodel._pydantic import dsn_core_schema

        return dsn_core_schema(cls)

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: Any, handler: Any) -> Any:
        """Describe the JSON Schema of a DSN field: a URI string."""
        from dotenvmodel._pydantic import dsn_json_schema

        return dsn_json_schema()

    @classmethod
    def _parse_url(cls, value: str) -> ParseResult:
        """Parse `value` into a `ParseResult`, rejecting malformed URLs.

        The default uses `urllib.parse.urlparse` and additionally rejects
        surrounding whitespace and ASCII control characters anywhere in the raw
        value, as `_has_unsafe_url_characters` describes. A subclass that
        supports extra authority syntax overrides this. A parse failure is
        reported with a fixed message raised outside any `except` block, so
        `__cause__`/`__context__` stay empty and the raw netloc text CPython may
        quote (which can include a password) never reaches the caller.
        """
        if _has_unsafe_url_characters(value):
            raise ValueError(_MALFORMED_URL)
        parsed = _parse_url_or_none(value)
        if parsed is None:
            raise ValueError(_MALFORMED_URL)
        return parsed

    @classmethod
    def _is_allowed_scheme(cls, scheme: str) -> bool:
        """Return whether `scheme` is accepted by this DSN type.

        The default accepts any member of `allowed_schemes`, and an empty
        `allowed_schemes` accepts every scheme. A subclass that accepts extra
        scheme forms overrides this and `_validate_scheme` together, so
        construction and parsing always agree on what is valid.
        """
        return not cls.allowed_schemes or scheme in cls.allowed_schemes

    @classmethod
    def _validate_scheme(cls, scheme: str) -> None:
        """Raise `ValueError` when `scheme` is not accepted.

        The message echoes only the scheme, never the rest of the value. A
        subclass that accepts more than `allowed_schemes` overrides this to
        name those forms in the diagnostic.
        """
        if not cls._is_allowed_scheme(scheme):
            schemes_str = " or ".join(cls.allowed_schemes)
            raise ValueError(f"URL scheme must be {schemes_str}, got: {scheme}")

    @classmethod
    def _validate_authority(cls, parsed: ParseResult) -> None:
        """Validate the authority of a single-host URL.

        Rejects an empty hostname (`http://user:pass@/`, `redis://:6379/0`), a
        host and port segment containing a comma, a semicolon, or whitespace,
        and a port that is not an integer in 0-65535. A comma or semicolon in
        that segment is authority confusion for a single-host DSN: a driver or
        intermediary can read it as an extra endpoint or a parameter. Rejecting
        it here fails consistently as a malformed authority instead of later as
        a port error. Semicolon is a legal RFC 3986 `reg-name` character, so
        this is a DSN-level rule rather than a URL grammar violation.

        Commas, semicolons, and spaces remain legal in the userinfo, so
        `http://u,1:p,w@example.com/path` and `http://user:my pass@example.com`
        are still accepted, as they are in the path, query, and fragment.
        """
        if cls.require_host and not parsed.hostname:
            raise ValueError(_MISSING_HOST)

        hostlist = parsed.netloc.rpartition("@")[2]
        if "," in hostlist or ";" in hostlist or any(char.isspace() for char in hostlist):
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
        """Get the URL path.

        This is `urllib.parse`'s view of the path. For a scheme stdlib treats
        as parameterized (`http`, `https`, and the other members of
        `urllib.parse.uses_params`), a `;` in the last path segment starts that
        segment's parameters, so `http://host/path;a=1` reports `/path` and
        keeps `a=1` in `.params`. A trailing bare `;` leaves `.params` empty
        and is dropped from the path too. For any other scheme, `;` stays part
        of the path and `.params` is always `""`.
        """
        return self.parsed.path

    @property
    def params(self) -> str:
        """Get the last path segment's `;`-separated parameters, without the `;`.

        These are path `;`-parameters rather than the query string (use
        `query_params` or `query` for `?`-delimited query parameters).

        This property delegates to `self.parsed.params`, which uses
        `urllib.parse.urlparse` under the default `_parse_url` hook. Under
        `urlparse`, for a scheme stdlib treats as parameterized (`http`,
        `https`, `ftp`, and the other members of `urllib.parse.uses_params`),
        this is the raw wire-level text after the first `;` of the final path
        segment: not percent-decoded, `+` kept literal, and any later `;`
        preserved, so `http://host/v1;k=a%20b+c` reports `k=a%20b+c`. It is
        `""` when there is no final-segment `;`, when the `;` is present but
        empty (`/;`, `/;?q=1`), or for any scheme outside
        `urllib.parse.uses_params` (`postgresql`, `redis`, and custom
        schemes), where `;` stays part of `.path`.

        An empty `.params` therefore does not prove that no `;` delimiter was
        present; when the exact raw spelling matters, check `str(dsn)`.
        """
        return self.parsed.params

    @property
    def query(self) -> str:
        """Get the URL query string, without the leading `?`.

        The query ends at the first `#`, which starts the fragment. This is
        `""` when the URL has no query or ends with a bare `?` (`/?`).
        """
        return self.parsed.query

    @property
    def fragment(self) -> str:
        """Get the raw URL fragment, without the leading `#`.

        This is `""` when the URL has no fragment or ends with a bare `#`, and
        it is never percent-decoded: the wire-level text is returned as-is, in
        line with `.parsed`, `str(dsn)`, and `.path`.
        """
        return self.parsed.fragment

    @property
    def query_params(self) -> Mapping[str, tuple[str, ...]]:
        """Get the parsed URL query parameters as a read-only mapping.

        Values are decoded with `urllib.parse.parse_qs` (percent escapes
        decoded, `+` read as a space) and kept in URL order; repeated keys are
        collected into a tuple and blank values are preserved, so `?flag=&k=v`
        becomes `{"flag": ("",), "k": ("v",)}`. A parameter without `=`
        (`?flag`) is also kept with an empty value. Both the mapping and its value
        tuples are immutable, so callers cannot mutate a DSN's parsed view.

        `PostgresDsn` resolves connection endpoints per libpq in `.hosts`;
        this view follows the standard form-encoding rules instead.
        """
        return MappingProxyType(
            {
                key: tuple(values)
                for key, values in parse_qs(self.query, keep_blank_values=True).items()
            }
        )

    @property
    def username(self) -> str | None:
        """Get the URL username (decoded from percent-encoding).

        Distinguishes an absent username (``None``, e.g. ``localhost/db``)
        from an explicitly empty one (``""``, e.g. ``:@localhost``). Lenient
        like `password`: `+` stays literal, ``%2540`` decodes once to
        ``%40``, and malformed escapes such as ``%ZZ`` are kept as-is.
        """
        raw_username = self.parsed.username
        return None if raw_username is None else unquote(raw_username)

    @property
    def password(self) -> str | None:
        """Get the URL password (decoded from percent-encoding).

        Distinguishes an absent password (``None``, e.g. ``user@host``) from an
        explicitly empty password (``""``, e.g. ``user:@host``).
        """
        raw_password = self.parsed.password
        return None if raw_password is None else unquote(raw_password)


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
    Hosts: exactly one; a comma-separated host list, a semicolon in the host
        and port segment, or an empty hostname is rejected at construction.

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

    allowed_schemes: ClassVar[tuple[str, ...]] = ("http", "https")


# The built-in PostgreSQL endpoint port and the fallback when a subclass sets
# `default_port` to None.
_POSTGRES_DEFAULT_PORT = 5432

# SQLAlchemy selects a dialect driver with a `postgresql+<driver>` scheme
# (`postgresql+asyncpg`); `urllib.parse` lowercases it like any other scheme.
_POSTGRES_DRIVER_SCHEME_PREFIX = "postgresql+"

# The wildcard form named in scheme diagnostics.
_POSTGRES_DRIVER_SCHEME_FORM = f"{_POSTGRES_DRIVER_SCHEME_PREFIX}<driver>"

# SQLAlchemy 2.x splits the dialect on `+` and then on `-`, so a driver is a
# single lowercase alphanumeric word starting with a letter (`asyncpg`,
# `psycopg2`, `psycopg2cffi`). Underscores are outside the URL scheme grammar
# and dashes would be read as a second dialect separator.
_POSTGRES_DRIVER_NAME = re.compile(r"[a-z][a-z0-9]*")


def _is_postgres_driver_scheme(scheme: str) -> bool:
    """True when `scheme` is SQLAlchemy's `postgresql+<driver>` form."""
    if not scheme.startswith(_POSTGRES_DRIVER_SCHEME_PREFIX):
        return False
    driver = scheme[len(_POSTGRES_DRIVER_SCHEME_PREFIX) :]
    return _POSTGRES_DRIVER_NAME.fullmatch(driver) is not None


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


# The highest valid TCP port; a query `port=` value is range-checked against it.
_MAX_PORT = 65535

# The only query parameters that describe endpoints. Every other parameter is
# left untouched so unrelated libpq options survive a DSN verbatim.
_LIBPQ_ENDPOINT_KEYS = frozenset({"host", "hostaddr", "port"})

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _parse_authority_endpoints(netloc: str) -> tuple[tuple[str, int | None], ...]:
    """Resolve every endpoint in a libpq (possibly multi-host) authority.

    libpq separates endpoints with literal commas and each entry is a
    `host[:port]` with bracketed IPv6 literals; the split happens after the
    last ``@`` and without unquoting, so ``@`` and ``,`` inside the password
    and percent-encoded socket hosts (`%2Fvar%2Frun%2Fpostgresql`) survive.
    A non-empty authority is always validated, even when a query `host=` later
    replaces its hosts, so a forgotten ``@`` cannot slip through.

    Returns `()` when the authority carries no host, leaving it to the caller
    to decide whether query parameters supply one or the DSN is hostless. An
    omitted port stays `None` so an authority's implicit ports are not read as
    an explicit list once query parameters replace its hosts.

    Raises:
        ValueError: when an entry is empty, whitespace, a malformed bracket
            literal, or carries an invalid port.
    """
    _, _, hostlist = netloc.rpartition("@")
    if not hostlist:
        return ()

    endpoints: list[tuple[str, int | None]] = []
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

        endpoints.append((hostname, port))
    return tuple(endpoints)


def _has_complete_percent_escapes(value: str) -> bool:
    """True when every `%` in `value` starts a two-hex-digit escape.

    `urllib.parse.unquote` silently keeps `%ZZ`, `%2`, and a trailing `%` as
    literal text while libpq rejects them, so they are checked here first.
    """
    index = value.find("%")
    while index >= 0:
        escape = value[index + 1 : index + 3]
        if len(escape) != 2 or any(char not in _HEX_DIGITS for char in escape):
            return False
        index = value.find("%", index + 3)
    return True


def _decode_libpq_uri_component_or_none(raw: str) -> str | None:
    """Decode one libpq URI query component, or `None` when it is unsafe.

    Mirrors libpq's `conninfo_uri_decode`: `+` stays literal (never a space),
    `%XX` escapes must be complete hex pairs, the decoded bytes must be valid
    UTF-8, and neither raw whitespace or C0 control characters nor decoded C0
    control characters are accepted. Returning `None` instead of raising keeps
    the caller's fixed-message `raise` outside any `except` block, so no part
    of the rejected text can chain into the reported error.
    """
    if any(char.isspace() or ord(char) < 0x20 for char in raw):
        return None
    if not _has_complete_percent_escapes(raw):
        return None
    try:
        decoded = unquote(raw, encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    if any(ord(char) < 0x20 for char in decoded):
        return None
    return decoded


def _extract_libpq_endpoint_params(query: str) -> tuple[str | None, str | None, str | None]:
    """Extract libpq `host`, `hostaddr`, and `port` from a URI query string.

    libpq splits the query on `&` only (`;` is data) and replaces a repeated
    key, so the last occurrence wins. Recognized keys are validated strictly:
    `host` without `=` and a value containing a raw `=` are malformed rather
    than silently ignored. Every other parameter is skipped untouched, so
    unrelated options survive even when their value is not a valid escape.

    `parse_qsl`/`unquote_plus` cannot express these rules — they decode `+` as
    a space and keep malformed escapes as literal text — so the segments are
    scanned directly.

    Returns `(host, hostaddr, port)`, where `None` means absent and `""` means
    explicitly empty.

    Raises:
        ValueError: when a recognized endpoint parameter is malformed.
    """
    host: str | None = None
    hostaddr: str | None = None
    port: str | None = None

    for segment in query.split("&"):
        if not segment:
            continue
        raw_key, separator, raw_value = segment.partition("=")
        key = _decode_libpq_uri_component_or_none(raw_key)
        if key not in _LIBPQ_ENDPOINT_KEYS:
            continue
        if separator != "=" or "=" in raw_value:
            raise ValueError(_MALFORMED_URL)
        value = _decode_libpq_uri_component_or_none(raw_value)
        if value is None:
            raise ValueError(_MALFORMED_URL)
        if key == "host":
            host = value
        elif key == "hostaddr":
            hostaddr = value
        else:
            port = value

    return host, hostaddr, port


def _is_ip_address(value: str) -> bool:
    """True when `value` is an IPv4 or unbracketed IPv6 literal."""
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _validate_query_host(entry: str) -> None:
    """Validate one decoded libpq `host=` entry.

    A leading `/` or `@` marks a Unix socket directory (Cloud SQL's
    `/cloudsql/proj:region:inst` and abstract sockets included), where colons
    and spaces are part of the path. Any other entry is a host name or IP
    literal: whitespace and brackets are rejected, and a colon is only legal
    inside an IPv6 literal.
    """
    if entry.startswith(("/", "@")):
        return
    if any(char.isspace() or char in "[]" for char in entry):
        raise ValueError(_MALFORMED_URL)
    if ":" in entry and not _is_ip_address(entry):
        raise ValueError(_MALFORMED_URL)


def _validate_hostaddr(entry: str) -> None:
    """Validate one decoded libpq `hostaddr=` entry: an unbracketed IP literal."""
    if not _is_ip_address(entry):
        raise ValueError(_MALFORMED_URL)


def _parse_query_port_list(raw_ports: str) -> tuple[int | None, ...]:
    """Resolve a libpq `port=` value into per-host ports.

    `""` is an explicit reset to the default port for every endpoint, while an
    empty slot in a list (`port=,5433`, `port=5433,`) leaves that slot on the
    default. Tokens are ASCII digits within 0..65535; leading zeros are legal
    and stripped before the range check so a huge digit string cannot reach
    `int()`.

    Returns the per-slot ports, where `None` means the slot keeps the default
    port.

    Raises:
        ValueError: when a token is not an ASCII integer in 0..65535.
    """
    if not raw_ports:
        return ()

    ports: list[int | None] = []
    for token in raw_ports.split(","):
        if not token:
            ports.append(None)
            continue
        if not (token.isascii() and token.isdigit()):
            raise ValueError(_INVALID_PORT)
        significant = token.lstrip("0")
        if len(significant) > len(str(_MAX_PORT)) or (significant and int(significant) > _MAX_PORT):
            raise ValueError(_INVALID_PORT)
        ports.append(int(significant) if significant else 0)
    return tuple(ports)


def _resolve_postgres_endpoints(
    parsed: ParseResult, default_port: int, *, require_host: bool = True
) -> tuple[tuple[tuple[str, int], ...], int]:
    """Resolve every endpoint of a PostgreSQL DSN.

    The single source of truth for construction-time validation and for
    `.hosts`/`.host`/`.port`, so the two can never disagree. Query parameters
    replace their authority counterparts (`host=` the host list, `port=` the
    port list, including an explicit `port=` reset), and each resolved slot
    uses libpq's `PQhost()` precedence: `host` when present, otherwise
    `hostaddr`. A single port broadcasts to every host, and a matching-length
    list pairs 1:1.

    Returns `(endpoints, hostless_port)`: the `(host, port)` pairs in URL
    order, and the port `.port` reports when there are no endpoints at all (a
    `require_host = False` subclass may still carry a query `port=`).

    Raises:
        ValueError: when no host resolves, or when host, hostaddr, and port
            counts cannot be paired.
    """
    auth_endpoints = _parse_authority_endpoints(parsed.netloc)
    auth_hosts = [host for host, _ in auth_endpoints]
    auth_ports = [port for _, port in auth_endpoints]
    if all(port is None for port in auth_ports):
        auth_ports = []

    query_host, query_hostaddr, query_port = _extract_libpq_endpoint_params(parsed.query)

    if query_host is None:
        hosts = auth_hosts
    elif not query_host:
        hosts = []
    else:
        hosts = query_host.split(",")
        for host in hosts:
            if host:
                _validate_query_host(host)

    hostaddrs: list[str] = []
    if query_hostaddr:
        hostaddrs = query_hostaddr.split(",")
        for hostaddr in hostaddrs:
            if hostaddr:
                _validate_hostaddr(hostaddr)

    if hosts and hostaddrs and len(hosts) != len(hostaddrs):
        raise ValueError(_HOST_HOSTADDR_COUNT_MISMATCH)

    ports = list(_parse_query_port_list(query_port)) if query_port is not None else auth_ports

    if not hosts and not hostaddrs:
        # A port list cannot outlive the hosts it would describe.
        if len(ports) > 1:
            raise ValueError(_HOST_PORT_COUNT_MISMATCH)
        if require_host:
            raise ValueError(_MISSING_HOST)
        hostless_port = ports[0] if len(ports) == 1 and ports[0] is not None else default_port
        return (), hostless_port

    resolved_hosts = [
        host or hostaddr for host, hostaddr in zip_longest(hosts, hostaddrs, fillvalue="")
    ]
    if not all(resolved_hosts):
        raise ValueError(_EMPTY_HOST_ENTRY)

    if not ports:
        return tuple((host, default_port) for host in resolved_hosts), default_port
    if len(ports) == 1:
        broadcast_port = default_port if ports[0] is None else ports[0]
        return tuple((host, broadcast_port) for host in resolved_hosts), default_port
    if len(ports) != len(resolved_hosts):
        raise ValueError(_HOST_PORT_COUNT_MISMATCH)
    return (
        tuple(
            (host, default_port if port is None else port)
            for host, port in zip(resolved_hosts, ports, strict=True)
        ),
        default_port,
    )


class PostgresDsn(BaseDsn):
    """A DSN type for PostgreSQL database URLs.

    Validates PostgreSQL connection strings, including libpq's
    comma-separated multi-host form and endpoint query parameters. Accepts
    `postgresql://` and `postgres://` schemes, plus SQLAlchemy's
    `postgresql+<driver>://` form. Default port is 5432 for any endpoint that
    omits one.

    When to use:
        - For PostgreSQL connection strings
        - When you need to extract database name, username, or password
        - When the connection targets several hosts (failover, read replicas)
        - When the endpoint lives in the query string: a Unix socket
          (`postgresql:///mydb?host=/var/run/postgresql`), Cloud SQL
          (`?host=/cloudsql/proj:region:inst`), or an address override
          (`?hostaddr=`)

    Allowed schemes: `postgresql`, `postgres`, and `postgresql+<driver>`
        (SQLAlchemy drivers such as `postgresql+asyncpg`). A driver suffix is a
        single lowercase alphanumeric word starting with a letter; it cannot
        be empty, contain a second `+`, `-`, `_`, or start with a digit.
    Default port: 5432

    Class Attributes:
        allowed_schemes: The explicit scheme allowlist, declared
            `ClassVar[tuple[str, ...]]`. An entry is always accepted, so it can
            also name one driver form (`("postgresql+asyncpg",)`).
        allow_driver: Whether the implicit `postgresql+<driver>` wildcard
            grammar is accepted, declared `ClassVar[bool]` and defaulting to
            `True`. Set it to `False` on a subclass to accept only its explicit
            `allowed_schemes`, which pins a single driver cleanly. A non-`bool`
            value raises `TypeError` when the subclass is defined or when a
            DSN is constructed, so a mutated knob fails closed. Explicit
            `allowed_schemes` entries always win over this knob.
        default_port: Default port for every endpoint that omits one, declared
            `ClassVar[int | None]`; a `None` override falls back to 5432.

    Query endpoint parameters (libpq §34.1.1.2):
        `host=` supplies the host list, `hostaddr=` an IP-address list, and
        `port=` a port list. Each one replaces its authority counterpart
        rather than merging with it. Within a slot `host` wins over
        `hostaddr` (libpq's `PQhost()`), so
        `postgresql://db.example.com/db?hostaddr=10.0.0.5` reports host
        `db.example.com`. A single `port=` value applies to every host, a
        list of the same length pairs positionally, an empty slot in the
        `port=` list keeps the default port, and an empty `port=` resets authority
        ports to the default. `+` stays literal; `%XX` escapes are decoded
        as UTF-8.

    Additional Properties:
        database: Database name extracted from the URL path, URL-decoded (the
            leading `/` is stripped before decoding)
        driver: SQLAlchemy driver name (`"asyncpg"`), or `None` for a plain
            `postgresql://` / `postgres://` DSN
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
        print(config.database_url.driver)    # None (a plain libpq scheme)
        print(config.database_url.database)  # mydb
        print(config.database_url.username)  # user
        print(config.database_url.password)  # pass (URL-decoded)
        ```

    Note:
        `.parsed` returns the raw `urllib.parse.ParseResult`, whose `.port` is
        single-host-oriented and on a multi-host DSN can raise, return `None`,
        or report another endpoint's port. Its `.hostname` can likewise be the
        combined host list, and an empty authority leaves both empty even when
        a query `host=` supplies the endpoint. Use `.hosts` for endpoints.

    See Also:
        - [`BaseDsn`][dotenvmodel.types.BaseDsn]: Base class with all properties.
        - [`HttpUrl`][dotenvmodel.types.HttpUrl]: For HTTP/HTTPS URLs.
    """

    allowed_schemes: ClassVar[tuple[str, ...]] = ("postgresql", "postgres")
    default_port: ClassVar[int | None] = _POSTGRES_DEFAULT_PORT
    allow_driver: ClassVar[bool] = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Reject a non-`bool` `allow_driver` as soon as a subclass is defined."""
        super().__init_subclass__(**kwargs)
        cls._allows_driver()

    @classmethod
    def _allows_driver(cls) -> bool:
        """Return `allow_driver`, raising `TypeError` for any non-`bool` value.

        The annotation says `bool`, but a subclass body or a later attribute
        assignment is untrusted at runtime. The knob is read through `Any` so
        the runtime check is the authority; the value is narrowed to `bool`
        before it is returned. The message names only the type: the value may
        be a credential-shaped string and must never be echoed.

        Raises:
            TypeError: when `allow_driver` is not a `bool`, including `1`, `0`,
                `"false"`, and `None`.
        """
        allow_driver: Any = cls.allow_driver
        if not isinstance(allow_driver, bool):
            raise TypeError(f"allow_driver must be a bool, got {type(allow_driver).__name__}")
        return allow_driver

    @classmethod
    @override
    def _is_allowed_scheme(cls, scheme: str) -> bool:
        """Accept an explicit allowlist entry or, while enabled, a driver scheme.

        `allowed_schemes` is authoritative: a pinned entry such as
        `("postgresql+asyncpg",)` is accepted even with `allow_driver = False`.
        The bool guard runs first so a mutated `allow_driver` fails closed even
        for a plain `postgresql://` scheme.
        """
        allow_driver = cls._allows_driver()
        if scheme in cls.allowed_schemes:
            return True
        return allow_driver and _is_postgres_driver_scheme(scheme)

    @classmethod
    @override
    def _validate_scheme(cls, scheme: str) -> None:
        """Reject schemes outside the allowlist and enabled driver grammar.

        The message echoes only the scheme, never the rest of the value. With
        the default policy and a non-empty `allowed_schemes` it names the
        libpq schemes first and the accepted driver form second. Disabling
        `allow_driver` drops the driver clause (accurate even when the
        allowlist pins one driver), and an empty allowlist is reported on its
        own rather than as an empty "must be" list.
        """
        if cls._is_allowed_scheme(scheme):
            return
        schemes_str = " or ".join(cls.allowed_schemes)
        if cls._allows_driver():
            accepted = (
                f"{schemes_str} (or {_POSTGRES_DRIVER_SCHEME_FORM})"
                if schemes_str
                else _POSTGRES_DRIVER_SCHEME_FORM
            )
        elif schemes_str:
            accepted = schemes_str
        else:
            raise ValueError(f"URL scheme is not allowed: {scheme}")
        raise ValueError(f"URL scheme must be {accepted}, got: {scheme}")

    @classmethod
    @override
    def _parse_url(cls, value: str) -> ParseResult:
        """Parse a single- or multi-host PostgreSQL URL.

        `urlparse` handles most DSNs; a multi-host list containing IPv6
        literals fails its bracketed-host check and is recovered by
        `_recover_libpq_multi_host`. Surrounding whitespace and ASCII control
        characters anywhere in the raw value are rejected before parsing,
        because `urlparse` strips some of them while a driver would still
        receive them.
        """
        if _has_unsafe_url_characters(value):
            raise ValueError(_MALFORMED_URL)
        parsed = _parse_url_or_none(value)
        if parsed is not None:
            # libpq requires a literal `scheme://` prefix; reject missing-slash
            # typos (`postgresql:/db?host=...`) that parse with an empty netloc.
            scheme_prefix = f"{parsed.scheme}://"
            if (
                cls._is_allowed_scheme(parsed.scheme)
                and value[: len(scheme_prefix)].lower() != scheme_prefix
                and any(
                    parameter is not None
                    for parameter in _extract_libpq_endpoint_params(parsed.query)
                )
            ):
                raise ValueError(_MALFORMED_URL)
            return parsed
        recovered = _recover_libpq_multi_host(value)
        if recovered is None:
            raise ValueError(_MALFORMED_URL)
        return recovered

    @classmethod
    def _effective_default_port(cls) -> int:
        """Return `default_port`, falling back to PostgreSQL's 5432 when unset."""
        return _POSTGRES_DEFAULT_PORT if cls.default_port is None else cls.default_port

    def _resolve_endpoints(self) -> tuple[tuple[tuple[str, int], ...], int]:
        """Resolve this DSN's endpoints and its hostless port fallback."""
        cls = type(self)
        return _resolve_postgres_endpoints(
            self.parsed, cls._effective_default_port(), require_host=cls.require_host
        )

    @classmethod
    @override
    def _validate_authority(cls, parsed: ParseResult) -> None:
        """Validate every authority and query-parameter endpoint.

        `;` stays data in a libpq host, as `PQconninfoParse` reads it, so this
        override never inherits the single-host semicolon rejection. A `;` in
        the port position is still an invalid port.
        """
        _resolve_postgres_endpoints(
            parsed, cls._effective_default_port(), require_host=cls.require_host
        )

    @property
    def hosts(self) -> tuple[tuple[str, int], ...]:
        """Get every endpoint as an ordered `(host, port)` pair.

        A single-host DSN yields a 1-tuple; a multi-host DSN yields one pair per
        comma-separated entry, in URL order; a hostless subclass with
        `require_host = False` yields `()`. Endpoints come from the authority
        plus any query `host=`/`hostaddr=`/`port=` parameters, resolved with
        libpq's `PQhost()` precedence (`host` over `hostaddr` per slot). An
        entry without a port resolves to this DSN's `default_port`.
        """
        return self._resolve_endpoints()[0]

    @property
    def driver(self) -> str | None:
        """Get the SQLAlchemy driver name, or `None` for a plain libpq scheme.

        `postgresql+asyncpg://...` reports `"asyncpg"`; `postgresql://` and
        `postgres://` report `None`.
        """
        scheme = self.scheme
        if scheme.startswith(_POSTGRES_DRIVER_SCHEME_PREFIX):
            return scheme[len(_POSTGRES_DRIVER_SCHEME_PREFIX) :]
        return None

    @property
    @override
    def host(self) -> str:
        """Get the primary (first) endpoint's host, or `""` when hostless."""
        hosts = self.hosts
        return hosts[0][0] if hosts else ""

    @property
    @override
    def port(self) -> int:
        """Get the primary endpoint's port, or the hostless/default port.

        For a subclass with `require_host = False`, a query `port=` still
        applies to a hostless DSN (for example, `postgresql:///mydb?port=5433`
        reports `5433`), while the same DSN without one reports `default_port`.
        """
        hosts, hostless_port = self._resolve_endpoints()
        return hosts[0][1] if hosts else hostless_port

    @property
    def database(self) -> str:
        """Get the database name from the path (decoded from percent-encoding).

        The leading ``/`` is stripped before decoding, so a leading ``%2F``
        (``postgresql://host/%2Fslashdb``) reads as ``/slashdb`` instead of
        being stripped. An empty path or a bare ``/`` is ``""``. Lenient like
        `username` and `password`: `+` stays literal and malformed escapes
        such as ``%ZZ`` are kept as-is.
        """
        if not self.path:
            return ""
        return unquote(self.path.lstrip("/"))


# The built-in Redis endpoint port and the fallback when a subclass sets
# `default_port` to None.
_REDIS_DEFAULT_PORT = 6379


class RedisDsn(BaseDsn):
    """A DSN type for Redis URLs.

    Validates that the URL follows Redis connection string format.
    Accepts both `redis://` and `rediss://` (SSL) schemes.
    `port` is always an `int`: the URL's explicit port, or 6379 when the
    URL omits one (an explicit `:0` is preserved).

    When to use:
        - For Redis connection strings
        - When you need to extract the database number

    Allowed schemes: `redis`, `rediss` (SSL)
    Default port: 6379
    Hosts: exactly one; a comma-separated host list, a semicolon in the host
        and port segment, or an empty hostname is rejected at construction.

    Additional Properties:
        port: The URL's port as an `int` (default 6379 when the URL omits one)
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

    allowed_schemes: ClassVar[tuple[str, ...]] = ("redis", "rediss")
    default_port: ClassVar[int | None] = _REDIS_DEFAULT_PORT

    @property
    @override
    def port(self) -> int:
        """Get the URL port, or `default_port` (`6379` by default) when omitted.

        Unlike `BaseDsn.port`, the return is never `None`: an explicit `:0` is
        preserved, a subclass's non-`None` `default_port` override is honored,
        and a subclass that sets `default_port = None` falls back to `6379`.
        """
        port = self.parsed.port
        if port is not None:
            return port
        if self.default_port is not None:
            return self.default_port
        return _REDIS_DEFAULT_PORT

    @property
    def database(self) -> int:
        """Get the Redis database number from the path."""
        if self.path and self.path != "/":
            try:
                return int(self.path.lstrip("/"))
            except ValueError:
                return 0
        return 0


# Built-in hook entries captured once at import time. Comparing against the raw
# class-dictionary objects keeps a later monkeypatch of a built-in class from
# validating itself, and `inspect.getattr_static` resolves an inherited entry
# without running a descriptor or `__getattribute__` on the subclass. Every
# construction-path hook a family defines must be listed here: an omitted hook
# would be inherited or overridden without inspection, so an overriding
# subclass would wrongly keep the built-in diagnostic.
_DSN_CONSTRUCTION_HOOKS: Final[Mapping[str, object]] = MappingProxyType(
    {
        # `__new__` is stored as an implicit static method, so the raw entry is
        # what `inspect.getattr_static` returns for an inherited `__new__`.
        "__new__": BaseDsn.__dict__["__new__"],
        "__init__": object.__dict__["__init__"],
    }
)

_BASE_DSN_HOOKS: Final[Mapping[str, object]] = MappingProxyType(
    {
        **_DSN_CONSTRUCTION_HOOKS,
        "_parse_url": BaseDsn.__dict__["_parse_url"],
        "_is_allowed_scheme": BaseDsn.__dict__["_is_allowed_scheme"],
        "_validate_scheme": BaseDsn.__dict__["_validate_scheme"],
        "_validate_authority": BaseDsn.__dict__["_validate_authority"],
    }
)

_POSTGRES_DSN_HOOKS: Final[Mapping[str, object]] = MappingProxyType(
    {
        **_DSN_CONSTRUCTION_HOOKS,
        "_parse_url": PostgresDsn.__dict__["_parse_url"],
        "_is_allowed_scheme": PostgresDsn.__dict__["_is_allowed_scheme"],
        "_validate_scheme": PostgresDsn.__dict__["_validate_scheme"],
        "_validate_authority": PostgresDsn.__dict__["_validate_authority"],
        "_allows_driver": PostgresDsn.__dict__["_allows_driver"],
        "_effective_default_port": PostgresDsn.__dict__["_effective_default_port"],
    }
)

# RFC 3986 §3.1 scheme, restricted to the lowercase spelling `urllib.parse`
# reports. An `allowed_schemes` entry is class metadata echoed in diagnostics,
# so a spelling no parsed URL can produce is treated as a custom policy.
_CANONICAL_SCHEME_NAME: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9+.\-]*")

# Every built-in DSN family. A class inheriting from more than one of them is a
# diamond whose inherited hooks disagree, so it has no single built-in path.
_DSN_FAMILIES: Final[tuple[type[BaseDsn], ...]] = (HttpUrl, PostgresDsn, RedisDsn)

_ABSENT_ATTRIBUTE: Final[object] = object()


def _is_canonical_scheme(entry: object) -> bool:
    """True for a plain `str` holding a lowercase RFC 3986 scheme name."""
    return type(entry) is str and _CANONICAL_SCHEME_NAME.fullmatch(entry) is not None


def _uses_builtin_dsn_validation(cls: type[BaseDsn]) -> bool:
    """Return whether `cls` reaches only the built-in DSN construction path.

    A `BaseDsn` subclass that configures nothing but the declarative class
    knobs (`allowed_schemes`, `require_host`, `default_port`, and
    `PostgresDsn`'s `allow_driver`) still raises the built-in fixed,
    credential-free messages, so a caller may surface those messages instead of
    a generic rejection. A subclass that replaces a construction, parsing, or
    validation hook, carries its own metaclass, or shapes a knob in a way the
    built-in validation never expects is arbitrary code whose exception prose
    may quote the rejected connection string; it does not qualify, and callers
    keep the generic diagnostic.

    Classification is fail-closed and deliberately unmemoized: class knobs and
    hooks are mutable at runtime, so a cached answer could outlive the code it
    describes. Hooks are compared by identity against the built-in
    class-dictionary entries captured at import time. Knobs are read with
    `inspect.getattr_static`, so a descriptor installed on one is never
    invoked here, and each must be a plain instance of its expected type: a
    `tuple` of canonical scheme names, a `bool` `require_host`, `None` or an
    `int` `default_port`, and for the `PostgresDsn` family a `bool`
    `allow_driver`.

    Args:
        cls: The declared `BaseDsn` subclass.

    Returns:
        True when `cls` inherits every built-in hook unchanged and declares
        only plain knob values.
    """
    # A custom metaclass can intercept construction, so it never qualifies.
    if type(cls) is not type:
        return False
    if sum(issubclass(cls, family) for family in _DSN_FAMILIES) > 1:
        return False
    is_postgres = issubclass(cls, PostgresDsn)
    expected_hooks = _POSTGRES_DSN_HOOKS if is_postgres else _BASE_DSN_HOOKS
    for name, expected in expected_hooks.items():
        if inspect.getattr_static(cls, name, _ABSENT_ATTRIBUTE) is not expected:
            return False
    schemes = inspect.getattr_static(cls, "allowed_schemes", _ABSENT_ATTRIBUTE)
    if type(schemes) is not tuple or not all(_is_canonical_scheme(entry) for entry in schemes):
        return False
    if type(inspect.getattr_static(cls, "require_host", _ABSENT_ATTRIBUTE)) is not bool:
        return False
    default_port = inspect.getattr_static(cls, "default_port", _ABSENT_ATTRIBUTE)
    if default_port is not None and type(default_port) is not int:
        return False
    if is_postgres:
        return type(inspect.getattr_static(cls, "allow_driver", _ABSENT_ATTRIBUTE)) is bool
    return True


def is_sensitive_type(tp: TypeForm[Any]) -> bool:
    """True when the (Optional-unwrapped) declared type holds a sensitive value.

    A field is sensitive when its ``Optional``/``Union``-unwrapped type is
    ``SecretStr`` or a ``BaseDsn`` subclass (e.g. ``HttpUrl``, ``PostgresDsn``,
    ``RedisDsn``); aliases are expanded first. The scalar check drives
    bare-``str`` re-wrapping after a validator hook; recursive masking
    decisions use ``contains_sensitive_type``. A type whose aliases cannot be
    resolved is reported as sensitive (fail closed): its contents are unknown,
    so the only safe rendering is the mask.

    This is deliberately scalar-only: it answers "can this annotation be
    constructed to wrap a bare ``str``?", so ``list[SecretStr]`` is ``False``.
    Use [`contains_sensitive_type`][dotenvmodel.types.contains_sensitive_type]
    for the recursive "does this field hold a secret?" question.

    Args:
        tp: The field's type annotation

    Returns:
        True if the field is declared as a sensitive scalar type
    """
    try:
        unwrapped = unwrap_optional(tp)
    except TypeAliasResolutionError:
        return True
    if isinstance(unwrapped, (str, ForwardRef)):
        return True
    return inspect.isclass(unwrapped) and issubclass(unwrapped, (SecretStr, BaseDsn))


def _contains_targets_resolved(
    node: Any,
    targets: tuple[type, ...],
    *,
    check_json_alias: bool,
    fail_closed_unresolved: bool = False,
) -> bool:
    if isinstance(node, (str, ForwardRef)):
        return fail_closed_unresolved
    if isinstance(node, list):
        return any(
            _contains_targets_resolved(
                arg,
                targets,
                check_json_alias=check_json_alias,
                fail_closed_unresolved=fail_closed_unresolved,
            )
            for arg in node
        )
    if inspect.isclass(node):
        if issubclass(node, targets):
            return True
        if issubclass(node, Enum):
            return any(isinstance(member.value, targets) for member in node)
        if check_json_alias and _is_runtime_json(node):
            # Json stays opaque to full resolution so recursive payloads can work.
            # A payload that cannot even be shallow-unwrapped is nevertheless an
            # unknown security boundary, so its input must be masked on failure.
            inner_type = getattr(node, "__inner_type__", None)
            if inner_type is not None:
                try:
                    unwrap_type_alias(inner_type)
                except TypeAliasResolutionError:
                    return True
            return False
        return False
    origin = get_origin(node)
    if origin is Literal:
        return any(
            isinstance(arg, Enum)
            and _contains_targets_resolved(
                type(arg),
                targets,
                check_json_alias=check_json_alias,
                fail_closed_unresolved=fail_closed_unresolved,
            )
            for arg in get_args(node)
        )
    if origin is Annotated:
        # Only the first argument is a type annotation; metadata entries are
        # arbitrary user data and may be plain strings.
        args = get_args(node)
        return bool(args) and _contains_targets_resolved(
            args[0],
            targets,
            check_json_alias=check_json_alias,
            fail_closed_unresolved=fail_closed_unresolved,
        )
    return any(
        _contains_targets_resolved(
            arg,
            targets,
            check_json_alias=check_json_alias,
            fail_closed_unresolved=fail_closed_unresolved,
        )
        for arg in get_args(node)
    )


def _contains_sensitive_resolved(node: Any) -> bool:
    return _contains_targets_resolved(
        node, (SecretStr, BaseDsn), check_json_alias=True, fail_closed_unresolved=True
    )


def _contains_unresolved_annotation(node: Any) -> bool:
    return _contains_targets_resolved(node, (), check_json_alias=False, fail_closed_unresolved=True)


def contains_sensitive_type(tp: TypeForm[Any]) -> bool:
    """True when a declared type holds a sensitive value at any nesting depth.

    Aliases are expanded first, and an alias that cannot be resolved fails
    closed as sensitive (its contents are unknown, so masking is the only safe
    answer). Recurses through collection wrappers, nested generics, unions,
    and ``Annotated[...]``, and inspects ``Enum`` classes and ``Literal[...]``
    ``Enum`` members whose member values wrap ``SecretStr`` or ``BaseDsn``:
    ``list[SecretStr]``, ``dict[str, SecretStr]``, ``set[BaseDsn]``,
    ``list[list[SecretStr]]``, ``list[SecretStr] | None``,
    ``Annotated[list[SecretStr], ...]``, ``type Token = SecretStr``,
    ``list[CredEnum]``, and ``Literal[CredEnum.PROD]`` are all sensitive.
    Masking decisions use this on the declared type rather than
    ``isinstance(value, ...)`` so a value that has not been wrapped yet cannot
    bypass redaction.

    Runtime ``Json[...]`` inner types are deliberately not inspected for
    sensitivity (only checked that their top-level payload alias can be
    unwrapped, failing closed if it cannot); JSON fields carrying secrets
    still need ``Field(sensitive=True)`` for wholesale masking.

    Args:
        tp: The field's type annotation

    Returns:
        True if the type or any type argument is a sensitive type
    """
    try:
        resolved = resolve_type_aliases(tp)
    except TypeAliasResolutionError:
        return True
    return _contains_sensitive_resolved(resolved)


def is_field_sensitive(
    *,
    sensitive: bool,
    field_type: TypeForm[Any] | None = None,
) -> bool:
    """True when a field is sensitive via ``Field(sensitive=True)`` or its type.

    The single canonical effective-sensitivity predicate combining an explicit
    ``sensitive=True`` opt-in with ``contains_sensitive_type(field_type)``.
    Runtime masking, schema introspection (``FieldSpec.sensitive``), constraint
    validation, and documentation rendering all share this decision so they
    cannot drift apart.

    Args:
        sensitive: Whether the field declared ``Field(sensitive=True)``
        field_type: The field's declared type annotation, or ``None`` when
            only the explicit flag is available

    Returns:
        True if the field is sensitive by explicit flag or declared type

    Raises:
        TypeError: If `sensitive` is not a `bool`.
    """
    if not isinstance(sensitive, bool):
        raise TypeError(f"sensitive must be bool, got {type(sensitive).__name__}")
    return sensitive or (field_type is not None and contains_sensitive_type(field_type))


_COLLECTION_CHOICE_TYPES = (list, tuple, set, frozenset, Mapping)
_SECRET_PLACEHOLDER = "<secret>"


def _unwrap_annotated_and_union_members(node: Any) -> list[Any]:
    """Return non-None union members with ``Annotated[...]`` unwrapped."""
    origin = get_origin(node)
    if origin is Annotated:
        args = get_args(node)
        return _unwrap_annotated_and_union_members(args[0]) if args else []
    if origin is UnionType or origin is Union:
        members: list[Any] = []
        for arg in get_args(node):
            if arg is not type(None):
                members.extend(_unwrap_annotated_and_union_members(arg))
        return members
    return [node]


def _is_dsn_only_sensitive_resolved(resolved: Any) -> bool:
    """True when ``resolved``'s sensitivity comes solely from scalar ``BaseDsn`` members."""
    members = _unwrap_annotated_and_union_members(resolved)
    has_dsn = False
    for member in members:
        if inspect.isclass(member) and issubclass(member, BaseDsn):
            has_dsn = True
        elif _contains_sensitive_resolved(member):
            return False
    return has_dsn


def _redact_choice_value(
    choice: object,
    *,
    sensitive: bool,
    field_type: TypeForm[Any] | None = None,
    type_sensitive: bool = False,
    mask_plain_type_sensitive: bool = False,
) -> object:
    """Return a redacted form of one ``choices`` entry for errors or docs.

    Shared by constraint-violation errors (``mask_plain_type_sensitive=False``)
    and documentation/example rendering (``mask_plain_type_sensitive=True``):

    - ``sensitive=True`` masks every entry wholesale as ``"<secret>"``.
    - Collection entries on any effectively sensitive field mask wholesale as
      ``"<secret>"`` so nested plaintext secrets or URL credentials never leak.
    - ``BaseDsn`` instances and plain-string choices on DSN fields have URL
      credentials redacted with ``redact_url_password()``.
    - Secret-bearing ``Enum`` plain-string members mask as ``"<secret>"``.
    - With ``mask_plain_type_sensitive=True``, plain-string choices on non-DSN
      sensitive types (such as ``SecretStr``, ``SecretStr | None``, or
      ``list[SecretStr]``) also mask as ``"<secret>"``.
    """
    if sensitive:
        return _SECRET_PLACEHOLDER

    effective_sensitive = is_field_sensitive(sensitive=type_sensitive, field_type=field_type) or (
        isinstance(choice, Enum) and contains_sensitive_type(type(choice))
    )
    unwrapped = choice.value if isinstance(choice, Enum) else choice

    if isinstance(unwrapped, _COLLECTION_CHOICE_TYPES) and effective_sensitive:
        return _SECRET_PLACEHOLDER

    if isinstance(unwrapped, BaseDsn):
        return redact_url_password(str.__str__(unwrapped))

    if isinstance(unwrapped, str):
        resolved: Any | None = None
        if field_type is not None:
            try:
                resolved = resolve_type_aliases(field_type)
            except TypeAliasResolutionError:
                # An unresolvable alias may hide a SecretStr or DSN: fail closed
                # rather than returning the choice unredacted.
                return _SECRET_PLACEHOLDER
            if _contains_unresolved_annotation(resolved):
                return _SECRET_PLACEHOLDER
        if resolved is not None and _is_dsn_only_sensitive_resolved(resolved):
            return redact_url_password(unwrapped)
        if effective_sensitive and (mask_plain_type_sensitive or isinstance(choice, Enum)):
            return _SECRET_PLACEHOLDER
        if resolved is not None and _contains_targets_resolved(
            resolved, (BaseDsn,), check_json_alias=False
        ):
            return redact_url_password(unwrapped)

    return choice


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

    Both the annotation and its inner type are unwrapped one alias level only
    (``unwrap_type_alias``): a JSON payload alias such as
    ``type JsonDict = dict[str, JsonValue]`` resolves to its container shape,
    while a recursive payload alias is never descended into. A payload alias
    that cannot be resolved leaves nothing a shape check could validate, so
    the annotation is reported as non-Json and coercion rejects it as
    unsupported.
    """
    resolved = unwrap_type_alias(field_type)
    if resolved is Json:
        return None
    if _is_runtime_json(resolved):
        inner_type = getattr(resolved, "__inner_type__", None)
        if inner_type is None:
            return None
        try:
            return unwrap_type_alias(inner_type)
        except TypeAliasResolutionError:
            return _NOT_JSON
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


def _format_timedelta_iso8601(value: timedelta) -> str:
    """Render a ``timedelta`` as the ISO-8601 duration ``parse_timedelta`` reads back.

    Decomposes the value with integer divmod on total microseconds, never
    ``total_seconds()``: that returns a float and rounds away the microsecond
    at the ``timedelta.max`` boundary. ``timedelta`` normalises itself to whole
    days, seconds, and microseconds, so a negative value is a leading ``-`` on
    the absolute total, which the ISO parser negates after parsing. Days are
    the largest unit emitted — the value is already normalised to days, so
    weeks would add nothing — and the ``T`` section is omitted when it would be
    empty (``P2D``).
    """
    total_us = ((value.days * 86_400) + value.seconds) * 1_000_000 + value.microseconds
    if total_us == 0:
        return "PT0S"

    sign = "-" if total_us < 0 else ""
    days, remainder = divmod(abs(total_us), 86_400_000_000)
    hours, remainder = divmod(remainder, 3_600_000_000)
    minutes, remainder = divmod(remainder, 60_000_000)
    seconds, microseconds = divmod(remainder, 1_000_000)

    time_parts: list[str] = []
    if hours:
        time_parts.append(f"{hours}H")
    if minutes:
        time_parts.append(f"{minutes}M")
    if seconds or microseconds:
        # Trailing zeros in the fractional part carry no information, and the
        # parser accepts any number of fraction digits.
        fraction = f".{microseconds:06d}".rstrip("0") if microseconds else ""
        time_parts.append(f"{seconds}{fraction}S")

    date_part = f"{days}D" if days else ""
    time_part = f"T{''.join(time_parts)}" if time_parts else ""
    return f"{sign}P{date_part}{time_part}"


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


def coerce_date(value: str, field_name: str, env_var_name: str) -> date:
    """Coerce a string to date using ISO 8601 format.

    When to use:
        - Called automatically when a field is typed as `date`
        - Can be called directly for parsing outside of config

    The whole string must be an ISO 8601 calendar date (`2025-01-15`). No
    implicit padding is stripped: a raw value keeps its whitespace unless the
    field opts into stripping through `strip_strings` / `Field(strip=True)`.

    Args:
        value: ISO 8601 date string
        field_name: Field name for error messages
        env_var_name: Environment variable name for error messages

    Returns:
        date object

    Raises:
        TypeCoercionError: If parsing fails
    """
    try:
        return date.fromisoformat(value)
    except ValueError as e:
        raise TypeCoercionError(
            field_name=field_name,
            value=value,
            error_msg=f"Invalid date format. Expected ISO 8601 format (e.g., '2025-01-15'). Error: {e}",
            field_type=date,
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
        TypeCoercionError: If parsing fails or the parsed root container does
            not match ``expected_type``. The error never carries the raw JSON
            text — ``value`` is ``None``, and the raise happens outside the
            ``except`` block with ``from None`` so neither ``__cause__`` nor
            ``__context__`` retains ``JSONDecodeError.doc``, which holds the
            whole payload. Parser line/column detail and the expected
            container type are kept in ``error_msg``.
    """
    # Resolve the declared shape before parsing so malformed external input
    # cannot bypass an alias failure or its fail-closed value redaction.
    shape = None
    if expected_type is not None:
        try:
            resolved_expected = unwrap_type_alias(expected_type)
        except TypeAliasResolutionError as exc:
            raise TypeCoercionError(
                field_name=field_name,
                value=SecretStr(SENSITIVE_MASK),
                error_msg=str(exc),
                field_type=expected_type,
                env_var_name=env_var_name,
            ) from exc
        shape = get_origin(resolved_expected) or resolved_expected

    parsed: Any = None
    json_error: str | None = None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as e:
        # Capture only position metadata; e.doc keeps the entire payload, so it
        # must not survive on the exception chain.
        json_error = f"{e.msg}: line {e.lineno} column {e.colno} (char {e.pos})"

    if json_error is not None:
        _raise_without_context(
            TypeCoercionError(
                field_name=field_name,
                value=None,
                error_msg=f"Invalid JSON format. Error: {json_error}",
                field_type=expected_type,
                env_var_name=env_var_name,
            )
        )

    # Basic shape validation if expected_type provided. A parameterized inner
    # type (Json[dict[str, bool]], Json[list[str]]) is a generic alias, so
    # normalize to its origin before comparing; element types stay unchecked.
    # An aliased inner type resolves to the same shape.
    if expected_type is not None:
        expected_container: str | None = None
        if shape is dict and not isinstance(parsed, dict):
            expected_container = "object (dict)"
        elif shape is list and not isinstance(parsed, list):
            expected_container = "array (list)"
        if expected_container is not None:
            _raise_without_context(
                TypeCoercionError(
                    field_name=field_name,
                    value=None,
                    error_msg=f"Expected JSON {expected_container}, got {type(parsed).__name__}",
                    field_type=expected_type,
                    env_var_name=env_var_name,
                )
            )

    # Only the root container was validated above, so `parsed` is trusted to be
    # `T`: element types inside a `Json[...]` shape stay unchecked.
    return cast(T, parsed)
