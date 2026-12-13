"""Tests for URL and DSN types (HttpUrl, PostgresDsn, RedisDsn)."""

from typing import Any

import pytest

from dotenvmodel import DotEnvConfig, Field, SecretStr, TypeCoercionError
from dotenvmodel.types import (
    BaseDsn,
    HttpUrl,
    PostgresDsn,
    RedisDsn,
    contains_sensitive_type,
    is_sensitive_type,
)
from tests.conftest import assert_secret_absent_from_chain


class CustomDsn(BaseDsn):
    """A custom DSN type exercising the base class's default parse and validation."""

    allowed_schemes = ("custom",)


class LibpqOnlyDsn(PostgresDsn):
    """A PostgreSQL DSN that accepts only the explicit libpq schemes."""

    allow_driver = False


class PinnedAsyncpgDsn(PostgresDsn):
    """A PostgreSQL DSN pinned to SQLAlchemy's asyncpg driver."""

    allowed_schemes = ("postgresql+asyncpg",)
    allow_driver = False


class DriverGrammarOnlyDsn(PostgresDsn):
    """A PostgreSQL DSN whose only accepted forms are wildcard driver schemes."""

    allowed_schemes = ()


class RejectAllSchemesDsn(PostgresDsn):
    """A PostgreSQL DSN with an empty allowlist and the driver wildcard disabled."""

    allowed_schemes = ()
    allow_driver = False


type AliasedCustomDsn = CustomDsn


class TestHttpUrl:
    """Test HttpUrl type."""

    def test_http_url_valid(self) -> None:
        """Test valid HTTP URL."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        config = Config.load_from_dict({"API_URL": "http://api.example.com/v1"})
        assert isinstance(config.api_url, HttpUrl)
        assert str(config.api_url) == "http://api.example.com/v1"

    def test_https_url_valid(self) -> None:
        """Test valid HTTPS URL."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        config = Config.load_from_dict({"API_URL": "https://api.example.com:8443/v1"})
        assert config.api_url.scheme == "https"
        assert config.api_url.host == "api.example.com"
        assert config.api_url.port == 8443
        assert config.api_url.path == "/v1"

    def test_http_url_with_query(self) -> None:
        """Test HTTP URL with query string."""

        class Config(DotEnvConfig):
            webhook_url: HttpUrl = Field()

        config = Config.load_from_dict({"WEBHOOK_URL": "https://example.com/webhook?token=abc123"})
        assert config.webhook_url.query == "token=abc123"

    def test_http_url_invalid_scheme(self) -> None:
        """Test HTTP URL with invalid scheme."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"API_URL": "ftp://example.com"})

        assert "URL scheme must be http or https" in str(exc_info.value)

    def test_http_url_no_scheme(self) -> None:
        """Test HTTP URL without scheme."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"API_URL": "example.com"})

        assert "URL must have a scheme" in str(exc_info.value)

    def test_http_url_no_host(self) -> None:
        """Test HTTP URL without host."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"API_URL": "http://"})

        assert "URL must have a host" in str(exc_info.value)

    def test_whitespace_only_value_is_not_unset(self) -> None:
        """A DSN retains its validation failure instead of resolving its default."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field(default="https://fallback.example.com")

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"API_URL": "   "})


class TestPostgresDsn:
    """Test PostgresDsn type."""

    def test_postgres_dsn_valid(self) -> None:
        """Test valid PostgreSQL DSN."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        config = Config.load_from_dict(
            {"DATABASE_URL": "postgresql://user:pass@localhost:5432/mydb"}
        )
        assert isinstance(config.database_url, PostgresDsn)
        assert config.database_url.scheme == "postgresql"
        assert config.database_url.host == "localhost"
        assert config.database_url.port == 5432
        assert config.database_url.database == "mydb"
        assert config.database_url.username == "user"
        assert config.database_url.password == "pass"

    def test_postgres_dsn_short_scheme(self) -> None:
        """Test PostgreSQL DSN with short scheme (postgres://)."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        config = Config.load_from_dict({"DATABASE_URL": "postgres://user:pass@localhost/mydb"})
        assert config.database_url.scheme == "postgres"
        assert config.database_url.port == 5432  # Default port
        assert config.database_url.database == "mydb"

    def test_postgres_dsn_without_credentials(self) -> None:
        """Test PostgreSQL DSN without username/password."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        config = Config.load_from_dict({"DATABASE_URL": "postgresql://localhost/mydb"})
        assert config.database_url.username is None
        assert config.database_url.password is None
        assert config.database_url.database == "mydb"

    def test_postgres_dsn_with_special_chars_password(self) -> None:
        """Test PostgreSQL DSN with special characters in password."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        config = Config.load_from_dict(
            {"DATABASE_URL": "postgresql://user:p@ssw0rd!@localhost/mydb"}
        )
        assert config.database_url.password == "p@ssw0rd!"

    def test_postgres_dsn_invalid_scheme(self) -> None:
        """Test PostgreSQL DSN with invalid scheme."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": "mysql://localhost/mydb"})

        assert "URL scheme must be postgresql or postgres" in str(exc_info.value)
        assert "(or postgresql+<driver>)" in str(exc_info.value)

    @pytest.mark.parametrize(
        ("url", "expected_driver"),
        [
            ("postgresql://localhost/mydb", None),
            ("postgres://localhost/mydb", None),
            ("postgresql+asyncpg://localhost/mydb", "asyncpg"),
            ("postgresql+psycopg://localhost/mydb", "psycopg"),
            ("postgresql+psycopg2://localhost/mydb", "psycopg2"),
            ("postgresql+pg8000://localhost/mydb", "pg8000"),
            ("POSTGRESQL+ASYNCPG://localhost/mydb", "asyncpg"),
        ],
        ids=[
            "postgresql",
            "postgres",
            "asyncpg",
            "psycopg",
            "psycopg2",
            "pg8000",
            "uppercase-scheme",
        ],
    )
    def test_sqlalchemy_driver_scheme(self, url: str, expected_driver: str | None) -> None:
        """SQLAlchemy driver schemes are accepted and expose their driver name."""
        dsn = PostgresDsn(url)

        assert dsn.driver == expected_driver
        assert str(dsn) == url

    def test_driver_scheme_preserves_multi_host_sockets_and_redaction(self) -> None:
        """Driver schemes keep every multi-host, socket, and redaction guarantee."""
        secret = "driver-s3cr3t-pw"
        url = f"postgresql+psycopg://dbuser:{secret}@primary.db:5432,replica.db:5433/appdb"

        dsn = PostgresDsn(url)

        assert dsn.driver == "psycopg"
        assert dsn.hosts == (("primary.db", 5432), ("replica.db", 5433))
        assert dsn.username == "dbuser"
        assert dsn.password == secret
        assert str(dsn) == url
        assert secret not in repr(dsn)

        socket_url = "postgresql+asyncpg://taskq:taskq@/taskq?host=/var/run/postgresql"
        socket_dsn = PostgresDsn(socket_url)

        assert socket_dsn.driver == "asyncpg"
        assert socket_dsn.hosts == (("/var/run/postgresql", 5432),)
        assert socket_dsn.password == "taskq"

    def test_driver_scheme_with_ipv6_host_list_loads_through_config(self) -> None:
        """Driver schemes use the IPv6 multi-host recovery path through real coercion."""
        secret = "driver-ipv6-secret"
        url = (
            f"postgresql+asyncpg://dbuser:{secret}@"
            "[::1]:5432,[2001:db8::1]:5433/appdb?sslmode=require"
        )

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        dsn = Config.load_from_dict({"DATABASE_URL": url}).database_url

        assert dsn.driver == "asyncpg"
        assert dsn.hosts == (("::1", 5432), ("2001:db8::1", 5433))
        assert str(dsn) == url
        assert secret not in repr(dsn)

    @pytest.mark.parametrize(
        ("url", "message"),
        [
            ("postgres+asyncpg://localhost/db", "URL scheme must be postgresql or postgres"),
            ("postgresql+://localhost/db", "URL scheme must be postgresql or postgres"),
            ("postgresql+a+b://localhost/db", "URL scheme must be postgresql or postgres"),
            ("postgresql+a-b://localhost/db", "URL scheme must be postgresql or postgres"),
            ("postgresql+1abc://localhost/db", "URL scheme must be postgresql or postgres"),
            (
                "postgresql+a_b://localhost/db",
                r"URL scheme must be postgresql or postgres \(or postgresql\+<driver>\), "
                r"got: postgresql\+a_b",
            ),
            (
                "postgresql+a b://localhost/db",
                r"URL scheme must be postgresql or postgres \(or postgresql\+<driver>\), "
                r"got: postgresql\+a b",
            ),
            (
                "postgresql+asyncpg:/db?host=/var/run/postgresql",
                "URL is malformed",
            ),
        ],
        ids=[
            "short-scheme-driver",
            "empty-driver",
            "multiple-drivers",
            "dash-in-driver",
            "leading-digit-driver",
            "underscore-in-driver",
            "space-in-driver",
            "missing-authority-slash",
        ],
    )
    def test_invalid_driver_scheme_rejected(self, url: str, message: str) -> None:
        """Every driver form outside the strict grammar fails at construction."""
        with pytest.raises(ValueError, match=message) as exc_info:
            PostgresDsn(url)

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @pytest.mark.parametrize(
        ("url", "expected_message"),
        [
            (
                "postgresql+a_b://dbuser:s3cr3t-pw@localhost/db",
                r"URL scheme must be postgresql or postgres \(or postgresql\+<driver>\), "
                r"got: postgresql\+a_b",
            ),
            (
                "postgresql+a b://dbuser:s3cr3t-pw@localhost/db",
                r"URL scheme must be postgresql or postgres \(or postgresql\+<driver>\), "
                r"got: postgresql\+a b",
            ),
        ],
        ids=["underscore-with-credentials", "space-with-credentials"],
    )
    def test_malformed_driver_scheme_with_credentials_never_leaks_password(
        self, url: str, expected_message: str
    ) -> None:
        """Malformed scheme tokens report the bad scheme without leaking credentials."""
        with pytest.raises(ValueError, match=expected_message) as exc_info:
            PostgresDsn(url)

        assert_secret_absent_from_chain(exc_info.value, "s3cr3t-pw")

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        with pytest.raises(TypeCoercionError, match=expected_message) as coercion_exc:
            Config.load_from_dict({"DATABASE_URL": url})

        assert coercion_exc.value.__cause__ is None
        assert coercion_exc.value.__context__ is None
        assert_secret_absent_from_chain(coercion_exc.value, "s3cr3t-pw")

    @pytest.mark.parametrize(
        "url",
        [
            "localhost/db",
            "://localhost/db",
            "db_user:s3cr3t-pw@localhost/db?next=https://example.com",
        ],
        ids=["host-path-only", "empty-scheme-before-delimiter", "schemeless-with-redirect"],
    )
    def test_schemeless_urls_report_missing_scheme_without_leaking_credentials(
        self, url: str
    ) -> None:
        """Genuinely scheme-less URLs keep the missing-scheme error and never echo creds."""
        with pytest.raises(
            ValueError, match=r"^URL must have a scheme \(postgresql or postgres\)$"
        ) as exc_info:
            PostgresDsn(url)

        assert_secret_absent_from_chain(exc_info.value, "s3cr3t-pw")

    def test_postgres_dsn_no_host(self) -> None:
        """Test PostgreSQL DSN without host."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": "postgresql:///mydb"})

        assert "URL must have a host" in str(exc_info.value)

    def test_non_numeric_port_rejected_at_construction(self) -> None:
        """A port that is not an integer fails when the DSN is constructed."""
        with pytest.raises(ValueError, match="invalid port"):
            PostgresDsn("postgresql://host:not-a-port/db")

    def test_out_of_range_port_rejected_at_construction(self) -> None:
        """A port outside 0-65535 fails when the DSN is constructed."""
        with pytest.raises(ValueError, match="invalid port"):
            PostgresDsn("postgresql://host:99999/db")

    def test_subclass_default_port_resolves_every_endpoint(self) -> None:
        """Postgres subclasses keep the documented default_port override contract."""

        class CustomPostgresDsn(PostgresDsn):
            default_port = 6543

        dsn = CustomPostgresDsn("postgresql://h1,h2:5433/db")

        assert dsn.hosts == (("h1", 6543), ("h2", 5433))
        assert dsn.port == 6543

        query_dsn = CustomPostgresDsn("postgresql:///db?host=h1,h2&port=,5433")

        assert query_dsn.hosts == (("h1", 6543), ("h2", 5433))
        assert query_dsn.port == 6543

    @pytest.mark.parametrize(
        ("url", "expected_user", "expected_password"),
        [
            ("postgresql:///mydb", None, None),
            ("postgresql://user:pass@/mydb", "user", "pass"),
        ],
        ids=["empty-authority", "userinfo-only"],
    )
    def test_subclass_require_host_false_allows_hostless_urls(
        self, url: str, expected_user: str | None, expected_password: str | None
    ) -> None:
        """Subclasses setting require_host = False accept hostless PostgreSQL URIs."""

        class SocketDsn(PostgresDsn):
            require_host = False

        dsn = SocketDsn(url)

        assert dsn.hosts == ()
        assert dsn.host == ""
        assert dsn.port == 5432
        assert dsn.database == "mydb"
        assert dsn.username == expected_user
        assert dsn.password == expected_password

    @pytest.mark.parametrize(
        ("override_port", "expected_port"),
        [
            (None, 5432),
            (6432, 6432),
        ],
        ids=["none-falls-back-to-postgres-default", "custom-default-port"],
    )
    def test_subclass_require_host_false_respects_default_port(
        self, override_port: int | None, expected_port: int
    ) -> None:
        """Hostless Postgres subclasses resolve .port through default_port."""

        class SocketDsn(PostgresDsn):
            require_host = False
            default_port = override_port

        dsn = SocketDsn("postgresql:///mydb")

        assert dsn.hosts == ()
        assert dsn.host == ""
        assert dsn.port == expected_port

    @pytest.mark.parametrize(
        ("url", "message"),
        [
            ("postgresql://:5432/mydb", "must have a host"),
            ("postgresql://h1,,h2/mydb", "must have a host"),
            ("postgresql://h1:/mydb", "invalid port"),
        ],
        ids=["port-without-host", "empty-host-segment", "empty-port"],
    )
    def test_subclass_require_host_false_still_rejects_malformed_authorities(
        self, url: str, message: str
    ) -> None:
        """Non-empty malformed authorities still fail closed when require_host is False."""

        class SocketDsn(PostgresDsn):
            require_host = False

        with pytest.raises(ValueError, match=message):
            SocketDsn(url)

    def test_multi_host_libpq_dsn_accepted(self) -> None:
        """A libpq multi-host DSN loads, keeping host/port aligned to the primary."""
        url = (
            "postgresql://user:pass@primary.db.internal:5432,"
            "replica.db.internal:5432/app?target_session_attrs=read-write"
        )

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        dsn = Config.load_from_dict({"DATABASE_URL": url}).database_url

        assert str(dsn) == url
        assert dsn.hosts == (("primary.db.internal", 5432), ("replica.db.internal", 5432))
        assert dsn.host == "primary.db.internal"
        assert dsn.port == 5432
        assert dsn.path == "/app"
        assert dsn.database == "app"
        assert dsn.username == "user"
        assert dsn.password == "pass"
        assert dsn.query == "target_session_attrs=read-write"

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("postgresql://h1:5432,h2:5433/db", (("h1", 5432), ("h2", 5433))),
            ("postgresql://h1,h2/db", (("h1", 5432), ("h2", 5432))),
            ("postgresql://h1:5433,h2/db", (("h1", 5433), ("h2", 5432))),
            ("postgresql://h1:0,h2/db", (("h1", 0), ("h2", 5432))),
            ("postgresql://[::1],[2001:db8::1]/db", (("::1", 5432), ("2001:db8::1", 5432))),
            ("postgresql://[::1],[2001:db8::1]", (("::1", 5432), ("2001:db8::1", 5432))),
            ("postgresql://h1:5432,[::1]:5433/db", (("h1", 5432), ("::1", 5433))),
            (
                "postgresql://[fe80::1%25eth0]:5432,h2/db",
                (("fe80::1%25eth0", 5432), ("h2", 5432)),
            ),
            (
                "postgresql://%2Fvar%2Frun%2Fpostgresql/db",
                (("%2Fvar%2Frun%2Fpostgresql", 5432),),
            ),
            (
                "postgresql://%2Ftmp%2Fpostgres%2Csocket/db",
                (("%2Ftmp%2Fpostgres%2Csocket", 5432),),
            ),
            ("postgresql://localhost/mydb", (("localhost", 5432),)),
        ],
        ids=[
            "explicit-ports",
            "default-ports",
            "mixed-ports",
            "explicit-zero-port",
            "multi-ipv6",
            "multi-ipv6-no-path",
            "hostname-and-ipv6",
            "ipv6-zone-id",
            "percent-encoded-socket",
            "percent-encoded-comma-in-socket",
            "single-host",
        ],
    )
    def test_multi_host_endpoints_resolved(
        self, url: str, expected: tuple[tuple[str, int], ...]
    ) -> None:
        """Every endpoint is exposed in URL order with its resolved port."""
        assert PostgresDsn(url).hosts == expected

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("postgresql://user:p@ss,word@h1:5432,h2:5433/db", (("h1", 5432), ("h2", 5433))),
            (
                "postgresql://user:p@ss,word@[::1],[2001:db8::1]/db",
                (("::1", 5432), ("2001:db8::1", 5432)),
            ),
        ],
        ids=["hostnames", "ipv6"],
    )
    def test_password_with_at_and_comma_stays_in_userinfo(
        self, url: str, expected: tuple[tuple[str, int], ...]
    ) -> None:
        """A literal '@' or ',' in the password must not split the host list."""
        dsn = PostgresDsn(url)

        assert dsn.hosts == expected
        assert dsn.username == "user"
        assert dsn.password == "p@ss,word"

    def test_semicolon_in_host_is_data_per_libpq(self) -> None:
        """`PQconninfoParse` reads `;` in a libpq host as data, so it is accepted."""
        dsn = PostgresDsn("postgresql://user:pw@host;params:5432/db")

        assert dsn.host == "host;params"
        assert dsn.hosts == (("host;params", 5432),)
        assert dsn.username == "user"
        assert dsn.password == "pw"
        assert dsn.database == "db"

    def test_multi_host_entries_keep_semicolon_as_data(self) -> None:
        """The single-host semicolon rule does not apply to libpq host lists."""
        dsn = PostgresDsn("postgresql://user:pw@h1;x,h2:5433/db")

        assert dsn.hosts == (("h1;x", 5432), ("h2", 5433))

    def test_semicolon_in_port_position_is_an_invalid_port(self) -> None:
        """A `;` after the colon is not host data, so it stays a port error."""
        with pytest.raises(ValueError, match="invalid port") as exc_info:
            PostgresDsn("postgresql://host:5432;other/db")

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @pytest.mark.parametrize(
        ("url", "message"),
        [
            ("postgresql://h1:,h2/db", "invalid port"),
            ("postgresql://h1,h2:/db", "invalid port"),
            ("postgresql://h1:5432,[::1]:/db", "invalid port"),
            ("postgresql://h1:notaport,h2/db", "invalid port"),
            ("postgresql://h1:99999,h2/db", "invalid port"),
            ("postgresql://h1:5432,h2:99999/db", "invalid port"),
            ("postgresql://h1,,h2/db", "must have a host"),
            ("postgresql://,h2/db", "must have a host"),
            ("postgresql://h1,/db", "must have a host"),
            ("postgresql://h1:5432,h2:5433,:5434/db", "must have a host"),
            ("postgresql://:5432", "must have a host"),
            ("postgresql:///mydb", "must have a host"),
            ("postgresql://user:pass@/mydb", "must have a host"),
            ("postgresql://h1, h2/db", "malformed"),
            ("postgresql://h1:5432,h2\x00/db", "malformed"),
            ("postgresql://h1:5432,h2\n/db", "malformed"),
            ("postgresql://[not-ipv6],h2/db", "malformed"),
            ("postgresql://h1:5432,[not-ipv6]/db", "malformed"),
            ("postgresql://[::1]:5432,[not-ipv6]:5433/db", "malformed"),
            ("postgresql://[::1]junk:5432,h2/db", "malformed"),
            ("postgresql://[::1]junk,h2/db", "malformed"),
            ("postgresql://[::1],h2\uff1a5432/db", "malformed"),
            ("postgresql://user:pw\uff1ax@[::1],[2001:db8::1]/db", "malformed"),
            ("//[::1", "malformed"),
        ],
        ids=[
            "empty-port-first",
            "empty-port-last",
            "empty-port-ipv6",
            "non-numeric-port",
            "port-out-of-range-first",
            "port-out-of-range-later",
            "empty-segment-middle",
            "empty-segment-first",
            "empty-segment-last",
            "missing-host-later",
            "missing-host-only",
            "missing-host-empty-authority",
            "missing-host-after-userinfo",
            "whitespace-entry",
            "control-character-entry",
            "stripped-newline-entry",
            "malformed-bracket-first",
            "malformed-bracket-later",
            "malformed-bracket-after-ipv6",
            "bracketed-host-with-junk-suffix",
            "bracketed-host-with-junk-suffix-without-port",
            "nfkc-hazard-in-later-host",
            "nfkc-hazard-in-userinfo",
            "scheme-less-malformed",
        ],
    )
    def test_invalid_authority_rejected_at_construction(self, url: str, message: str) -> None:
        """Every entry fails closed on structural or port errors."""
        with pytest.raises(ValueError, match=message) as exc_info:
            PostgresDsn(url)

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @pytest.mark.parametrize(
        "url",
        [
            "postgresql://dbuser:s3cr3t-pw/appdb",
            "postgresql://dbuser:s3cr3t-pw:123/appdb",
            "postgresql://dbuser:s3cr3t-pw,other/appdb",
            "postgresql://dbuser:my,s3cr3t-pw/appdb",
            "postgresql://user:s3cr3t-pw@h1.app:bad,h2.app:5432/appdb",
            "postgresql://user:s3cr3t-pw@h1.app:5432,[not-ipv6]/appdb",
            "postgresql://user:s3cr3t-pw/db?host=/var/run/postgresql",
            "postgresql://db/db?host=s3cr3t-pw:5432",
        ],
        ids=[
            "port-position",
            "port-position-colon-password-with-numeric-tail",
            "port-position-comma-tail",
            "port-position-literal-comma",
            "userinfo-and-invalid-port",
            "userinfo-and-malformed-bracket",
            "forgotten-at-with-query-host",
            "password-in-query-host",
        ],
    )
    def test_invalid_port_error_sanitizes_password_and_exception_chain(self, url: str) -> None:
        """No rejected DSN form leaks its password or a chained cause."""
        secret = "s3cr3t-pw"

        with pytest.raises(ValueError) as exc_info:
            PostgresDsn(url)

        error = exc_info.value
        assert secret not in str(error)
        assert error.__cause__ is None
        assert error.__context__ is None

    @pytest.mark.parametrize(
        ("url", "expected_path", "expected_database"),
        [
            ("postgresql://taskq:taskq@/taskq?host=/var/run/postgresql", "/taskq", "taskq"),
            ("postgresql:///taskq?host=/var/run/postgresql", "/taskq", "taskq"),
            ("postgresql://?host=/var/run/postgresql", "", ""),
        ],
        ids=["userinfo", "empty-authority", "no-path"],
    )
    def test_unix_socket_query_host_accepted(
        self, url: str, expected_path: str, expected_database: str
    ) -> None:
        """An empty authority is valid when the query supplies the socket host."""
        dsn = PostgresDsn(url)

        assert dsn.hosts == (("/var/run/postgresql", 5432),)
        assert dsn.host == "/var/run/postgresql"
        assert dsn.port == 5432
        assert dsn.path == expected_path
        assert dsn.database == expected_database
        assert dsn.query == "host=/var/run/postgresql"
        assert str(dsn) == url
        assert "postgresql://" in repr(dsn)

    def test_unix_socket_query_host_keeps_credentials(self) -> None:
        """Userinfo and query endpoints coexist, and repr masks the password."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        url = "postgresql://taskq:taskq@/taskq?host=/var/run/postgresql"

        dsn = Config.load_from_dict({"DATABASE_URL": url}).database_url

        assert isinstance(dsn, PostgresDsn)
        assert str(dsn) == url
        assert dsn.username == "taskq"
        assert dsn.password == "taskq"
        assert dsn.database == "taskq"
        assert dsn.hosts == (("/var/run/postgresql", 5432),)
        shown = repr(dsn)
        assert "postgresql://taskq:***@/taskq?host=/var/run/postgresql" in shown
        assert "taskq:taskq@" not in shown

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (
                "postgresql:///db?host=/cloudsql/proj:region:inst",
                (("/cloudsql/proj:region:inst", 5432),),
            ),
            ("postgresql:///db?host=@/var/run/postgresql", (("@/var/run/postgresql", 5432),)),
            (
                "postgresql:///db?host=%2Fvar%2Frun%2Fpostgresql",
                (("/var/run/postgresql", 5432),),
            ),
            ("postgresql:///db?host=/tmp/a+b", (("/tmp/a+b", 5432),)),
            ("postgresql:///db?host=/tmp/my%20pg", (("/tmp/my pg", 5432),)),
            ("postgresql:///db?host=/tmp/a%3Db", (("/tmp/a=b", 5432),)),
            ("postgresql:///db?%68ost=/var/run/postgresql", (("/var/run/postgresql", 5432),)),
            ("POSTGRESQL:///db?host=/var/run/postgresql", (("/var/run/postgresql", 5432),)),
            ("postgresql:///db?host=127.0.0.1", (("127.0.0.1", 5432),)),
            ("postgresql:///db?host=::1", (("::1", 5432),)),
            ("postgresql:///db?host=fe80::1%25eth0", (("fe80::1%eth0", 5432),)),
            ("postgresql:///db?hostaddr=10.0.0.5", (("10.0.0.5", 5432),)),
            (
                "postgresql://db.example.com/db?hostaddr=10.0.0.5",
                (("db.example.com", 5432),),
            ),
            ("postgresql://db.example.com/db?hostaddr=", (("db.example.com", 5432),)),
            (
                "postgresql:///db?host=/var/run/postgresql,db.int&hostaddr=,10.0.0.2",
                (("/var/run/postgresql", 5432), ("db.int", 5432)),
            ),
            (
                "postgresql:///db?host=h1,&hostaddr=10.0.0.1,10.0.0.2",
                (("h1", 5432), ("10.0.0.2", 5432)),
            ),
            (
                "postgresql:///db?host=h1%2Ch2&port=5432%2C5433",
                (("h1", 5432), ("h2", 5433)),
            ),
        ],
        ids=[
            "cloud-sql-socket",
            "abstract-socket",
            "percent-encoded-socket",
            "literal-plus-in-socket",
            "encoded-space-in-socket",
            "encoded-equals-in-socket",
            "percent-encoded-key",
            "uppercase-scheme",
            "ipv4",
            "unbracketed-ipv6",
            "ipv6-zone-id",
            "hostaddr-only",
            "host-over-hostaddr",
            "empty-hostaddr",
            "mixed-socket-and-tcp",
            "empty-host-slot-backed-by-hostaddr",
            "encoded-comma-lists",
        ],
    )
    def test_query_endpoint_hosts_resolved(
        self, url: str, expected: tuple[tuple[str, int], ...]
    ) -> None:
        """Query host/hostaddr entries decode like libpq and resolve per slot."""
        assert PostgresDsn(url).hosts == expected

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (
                "postgresql:///db?hostaddr=10.0.0.1,10.0.0.2&port=5432,5433",
                (("10.0.0.1", 5432), ("10.0.0.2", 5433)),
            ),
            ("postgresql:///db?host=h1,h2&port=5433,5434", (("h1", 5433), ("h2", 5434))),
            ("postgresql:///db?host=h1,h2&port=5433", (("h1", 5433), ("h2", 5433))),
            ("postgresql:///db?host=h1,h2&port=,5433", (("h1", 5432), ("h2", 5433))),
            ("postgresql:///db?host=h1,h2&port=5433,", (("h1", 5433), ("h2", 5432))),
            ("postgresql:///db?host=h1,h2&port=", (("h1", 5432), ("h2", 5432))),
            ("postgresql:///db?host=h&port=0000005432", (("h", 5432),)),
            ("postgresql:///db?host=h&port=65535", (("h", 65535),)),
            ("postgresql:///db?host=h&port=0", (("h", 0),)),
        ],
        ids=[
            "hostaddr-paired",
            "pairwise",
            "broadcast",
            "leading-empty-slot",
            "trailing-empty-slot",
            "reset-to-default",
            "leading-zeros",
            "maximum-port",
            "explicit-zero",
        ],
    )
    def test_query_port_list_resolved(
        self, url: str, expected: tuple[tuple[str, int], ...]
    ) -> None:
        """Query ports broadcast, pair 1:1, keep empty slots on the default, or reset."""
        assert PostgresDsn(url).hosts == expected

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("postgresql://auth.example.com:1111/db?host=q1&port=2222", (("q1", 2222),)),
            ("postgresql:///db?host=a&host=b", (("b", 5432),)),
            (
                "postgresql:///db?hostaddr=10.0.0.1&hostaddr=10.0.0.2",
                (("10.0.0.2", 5432),),
            ),
            ("postgresql:///db?host=h1&port=1111&port=2222", (("h1", 2222),)),
            ("postgresql://h1:1111/db?port=", (("h1", 5432),)),
            ("postgresql://h1,h2/db?host=h3", (("h3", 5432),)),
            (
                "postgresql://h1:5433,h2/db?host=h3,h4",
                (("h3", 5433), ("h4", 5432)),
            ),
            ("postgresql://h1:5433/db?host=h2,h3", (("h2", 5433), ("h3", 5433))),
        ],
        ids=[
            "host-and-port",
            "repeated-host",
            "repeated-hostaddr",
            "repeated-port",
            "empty-port-resets-authority",
            "omitted-authority-ports",
            "mixed-authority-ports-paired",
            "authority-port-broadcast",
        ],
    )
    def test_query_endpoints_replace_authority(
        self, url: str, expected: tuple[tuple[str, int], ...]
    ) -> None:
        """Query parameters replace authority endpoints, last repeated key winning."""
        assert PostgresDsn(url).hosts == expected

    @pytest.mark.parametrize(
        "query",
        [
            "host=/var/run/postgresql&options=-c%20search_path=public",
            "host=/var/run/postgresql&flag",
            "host=/var/run/postgresql&app=100%",
        ],
        ids=["options", "valueless-flag", "unescaped-percent-in-unrelated-value"],
    )
    def test_unrelated_query_parameters_preserved(self, query: str) -> None:
        """Only endpoint parameters are read; every other parameter survives."""
        url = f"postgresql:///db?{query}"

        dsn = PostgresDsn(url)

        assert dsn.hosts == (("/var/run/postgresql", 5432),)
        assert dsn.query == query
        assert str(dsn) == url

    def test_require_host_false_subclass_resolves_query_endpoints(self) -> None:
        """SocketDsn subclasses accept query hosts and a hostless query port."""

        class SocketDsn(PostgresDsn):
            require_host = False

        with_query_host = SocketDsn("postgresql:///mydb?host=/var/run/postgresql")
        assert with_query_host.hosts == (("/var/run/postgresql", 5432),)
        assert with_query_host.host == "/var/run/postgresql"
        assert with_query_host.port == 5432

        with_query_port = SocketDsn("postgresql:///mydb?port=5433")
        assert with_query_port.hosts == ()
        assert with_query_port.host == ""
        assert with_query_port.port == 5433

        with_zero_query_port = SocketDsn("postgresql:///mydb?port=0")
        assert with_zero_query_port.hosts == ()
        assert with_zero_query_port.port == 0

        assert SocketDsn("postgresql:///mydb").port == 5432

    def test_require_host_false_subclass_rejects_port_list_without_hosts(self) -> None:
        """A hostless DSN cannot carry a port list describing more than one endpoint."""

        class SocketDsn(PostgresDsn):
            require_host = False

        with pytest.raises(ValueError, match="port count") as exc_info:
            SocketDsn("postgresql:///mydb?port=5432,5433")

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @pytest.mark.parametrize(
        ("url", "message"),
        [
            ("postgresql://h1:notaport/db?host=/var/run/postgresql", "invalid port"),
            ("postgresql://h1,,h2/db?host=/var/run/postgresql", "must have a host"),
        ],
        ids=["invalid-authority-port", "empty-authority-slot"],
    )
    def test_authority_validated_even_when_query_replaces_hosts(
        self, url: str, message: str
    ) -> None:
        """A query host= does not exempt the authority from validation."""
        with pytest.raises(ValueError, match=message) as exc_info:
            PostgresDsn(url)

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @pytest.mark.parametrize(
        ("url", "message"),
        [
            ("postgresql:///db?host=", "must have a host"),
            ("postgresql://localhost/db?host=", "must have a host"),
            ("postgresql:///db?host=h1,,h2", "empty host entry"),
            ("postgresql:///db?host=h1,", "empty host entry"),
            ("postgresql:///db?host=h1,&hostaddr=10.0.0.1,", "empty host entry"),
            (
                "postgresql:///db?host=h1,,h2&hostaddr=10.0.0.1,,10.0.0.3",
                "empty host entry",
            ),
            ("postgresql:///db?hostaddr=127.0.0.1,", "empty host entry"),
            ("postgresql:///db?host=h1,h2&hostaddr=10.0.0.1", "host and hostaddr"),
            ("postgresql:///db?host=h1,h2&port=5432,5433,5434", "port count"),
            ("postgresql:///db?host=h1&port=5432,5433", "port count"),
            ("postgresql://h1:5433,h2:5434/db?host=h3", "port count"),
            ("postgresql://h1:5433,h2/db?host=h3", "port count"),
            ("postgresql:///db?host", "malformed"),
            ("postgresql:///db?%68ost", "malformed"),
            ("postgresql:///db?port", "malformed"),
            ("postgresql:///db?host=/tmp/a=b", "malformed"),
            ("postgresql:///db?host=localhost:5432", "malformed"),
            ("postgresql:///db?host=[::1]", "malformed"),
            ("postgresql:///db?hostaddr=not-an-ip", "malformed"),
            ("postgresql:///db?hostaddr=[::1]", "malformed"),
            ("postgresql:///db?host=h&port=abc", "invalid port"),
            ("postgresql:///db?host=h&port=-1", "invalid port"),
            ("postgresql:///db?host=h&port=65536", "invalid port"),
            ("postgresql:///db?host=h&port=\u0661\u0662\u0663", "invalid port"),
            (f"postgresql:///db?host=h&port={'9' * 5000}", "invalid port"),
            ("postgresql:///db?host=/var/run/pg\t", "malformed"),
            ("postgresql:///db?host=/var/run/pg\n", "malformed"),
            ("postgresql:///db?host=/var/run/pg\r", "malformed"),
            ("postgresql://h/db?options=a\tb", "malformed"),
            ("postgresql:///db?host=%00", "malformed"),
            ("postgresql:///db?host=%0a", "malformed"),
            ("postgresql:///db?host=%ZZ", "malformed"),
            ("postgresql:///db?host=%2", "malformed"),
            ("postgresql:///db?host=%", "malformed"),
            ("postgresql:///db?host=%FF", "malformed"),
            ("postgresql:///db?host=%20", "malformed"),
            ("postgresql:///db?host=h1,%20h2", "malformed"),
            ("postgresql:///db?host=/tmp/my pg", "malformed"),
            ("postgresql:///db?host=h 1", "malformed"),
            ("postgresql:/db?host=/var/run/postgresql", "malformed"),
            ("postgresql:db?host=/var/run/postgresql", "malformed"),
            (
                "postgresql:/db?host=/var/run/postgresql&application_name=https://example.com",
                "malformed",
            ),
        ],
        ids=[
            "empty-query-host",
            "empty-query-host-over-authority",
            "empty-host-slot",
            "trailing-empty-host-slot",
            "empty-host-slot-with-empty-hostaddr",
            "both-empty-in-later-slot",
            "trailing-empty-hostaddr-slot",
            "host-hostaddr-count-mismatch",
            "host-port-count-mismatch",
            "single-host-multi-port",
            "authority-ports-vs-query-host",
            "mixed-authority-ports-vs-query-host",
            "bare-host",
            "bare-percent-encoded-host",
            "bare-port",
            "extra-raw-equals",
            "port-in-query-host",
            "bracketed-query-host",
            "non-ip-hostaddr",
            "bracketed-hostaddr",
            "non-numeric-port",
            "negative-port",
            "port-above-range",
            "non-ascii-port",
            "giant-port",
            "raw-tab",
            "raw-newline",
            "raw-carriage-return",
            "unrelated-option-raw-tab",
            "encoded-nul",
            "encoded-newline",
            "malformed-hex-escape",
            "truncated-hex-escape",
            "trailing-percent",
            "invalid-utf8",
            "encoded-whitespace",
            "decoded-whitespace-in-later-host",
            "raw-whitespace-in-socket",
            "raw-whitespace-in-host",
            "missing-authority-slash",
            "missing-authority-slashes",
            "missing-authority-slash-with-url-option",
        ],
    )
    def test_invalid_query_endpoint_rejected_at_construction(self, url: str, message: str) -> None:
        """Malformed or unsafe query endpoints fail closed with a sanitized error."""
        with pytest.raises(ValueError, match=message) as exc_info:
            PostgresDsn(url)

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None


class TestPostgresDriverPolicy:
    """Test `PostgresDsn.allow_driver` and its explicit-allowlist precedence."""

    def test_default_policy_message_is_unchanged(self) -> None:
        """The default policy keeps the existing scheme diagnostic byte for byte."""
        with pytest.raises(ValueError) as exc_info:
            PostgresDsn("mysql://localhost/db")

        assert (
            str(exc_info.value)
            == "URL scheme must be postgresql or postgres (or postgresql+<driver>), got: mysql"
        )

    @pytest.mark.parametrize("scheme", ["postgresql", "postgres"])
    def test_allow_driver_false_still_accepts_libpq_schemes(self, scheme: str) -> None:
        """Disabling the wildcard leaves the explicit allowlist working."""
        dsn = LibpqOnlyDsn(f"{scheme}://localhost/db")

        assert dsn.scheme == scheme
        assert dsn.driver is None

    @pytest.mark.parametrize("scheme", ["postgresql+asyncpg", "postgresql+psycopg2"])
    def test_allow_driver_false_rejects_implicit_driver_schemes(self, scheme: str) -> None:
        """A driver scheme outside the allowlist reports no wildcard clause."""
        with pytest.raises(ValueError) as exc_info:
            LibpqOnlyDsn(f"{scheme}://localhost/db")

        assert str(exc_info.value) == f"URL scheme must be postgresql or postgres, got: {scheme}"

    def test_pinned_driver_scheme_is_accepted_with_allow_driver_false(self) -> None:
        """An explicit allowlist entry stays authoritative when the wildcard is off."""
        dsn = PinnedAsyncpgDsn("postgresql+asyncpg://user:pass@localhost/db")

        assert dsn.driver == "asyncpg"
        assert dsn.database == "db"

    def test_pinned_driver_scheme_supports_recovered_ipv6(self) -> None:
        """Explicit driver pinning survives IPv6 multi-host parsing and component decoding."""
        dsn = PinnedAsyncpgDsn(
            "postgresql+asyncpg://user%40x:p%40ss@[::1],[2001:db8::1]/my%20db#primary"
        )

        assert dsn.hosts == (("::1", 5432), ("2001:db8::1", 5432))
        assert dsn.username == "user@x"
        assert dsn.database == "my db"
        assert dsn.fragment == "primary"

    def test_allow_driver_false_rejects_driver_after_ipv6_recovery(self) -> None:
        """The wildcard remains disabled when the authority needs IPv6 recovery."""
        secret = "recovered-driver-s3cr3t"

        with pytest.raises(ValueError) as exc_info:
            LibpqOnlyDsn(f"postgresql+asyncpg://dbuser:{secret}@[::1],[2001:db8::1]/db")

        assert str(exc_info.value) == (
            "URL scheme must be postgresql or postgres, got: postgresql+asyncpg"
        )
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert_secret_absent_from_chain(exc_info.value, secret)

    @pytest.mark.parametrize("scheme", ["postgresql", "postgresql+psycopg"])
    def test_pinned_driver_scheme_rejects_every_other_scheme(self, scheme: str) -> None:
        """Pinning one driver rejects the other libpq and driver forms."""
        with pytest.raises(ValueError) as exc_info:
            PinnedAsyncpgDsn(f"{scheme}://localhost/db")

        assert str(exc_info.value) == f"URL scheme must be postgresql+asyncpg, got: {scheme}"

    def test_empty_allowlist_with_default_policy_accepts_driver_schemes(self) -> None:
        """Without explicit schemes the wildcard grammar is the only accepted form."""
        dsn = DriverGrammarOnlyDsn("postgresql+asyncpg://localhost/db")

        assert dsn.driver == "asyncpg"

    @pytest.mark.parametrize(
        ("dsn_type", "url", "expected_message"),
        [
            (
                DriverGrammarOnlyDsn,
                "postgresql://localhost/db",
                "URL scheme must be postgresql+<driver>, got: postgresql",
            ),
            (
                RejectAllSchemesDsn,
                "postgresql://localhost/db",
                "URL scheme is not allowed: postgresql",
            ),
            (
                RejectAllSchemesDsn,
                "postgresql+asyncpg://localhost/db",
                "URL scheme is not allowed: postgresql+asyncpg",
            ),
        ],
        ids=["wildcard-only", "reject-all-libpq", "reject-all-driver"],
    )
    def test_empty_allowlist_diagnostics(
        self, dsn_type: type[PostgresDsn], url: str, expected_message: str
    ) -> None:
        """An empty allowlist never produces an empty list in the diagnostic."""
        with pytest.raises(ValueError) as exc_info:
            dsn_type(url)

        assert str(exc_info.value) == expected_message

    @pytest.mark.parametrize(
        ("dsn_type", "url", "expected_message"),
        [
            (
                PostgresDsn,
                "mysql://dbuser:scheme-policy-s3cr3t@localhost/db",
                "URL scheme must be postgresql or postgres (or postgresql+<driver>), got: mysql",
            ),
            (
                LibpqOnlyDsn,
                "postgresql+asyncpg://dbuser:scheme-policy-s3cr3t@localhost/db",
                "URL scheme must be postgresql or postgres, got: postgresql+asyncpg",
            ),
            (
                DriverGrammarOnlyDsn,
                "postgresql://dbuser:scheme-policy-s3cr3t@localhost/db",
                "URL scheme must be postgresql+<driver>, got: postgresql",
            ),
            (
                RejectAllSchemesDsn,
                "postgresql+asyncpg://dbuser:scheme-policy-s3cr3t@localhost/db",
                "URL scheme is not allowed: postgresql+asyncpg",
            ),
        ],
        ids=["default", "libpq-only", "wildcard-only", "reject-all"],
    )
    def test_scheme_diagnostics_never_echo_credentials(
        self, dsn_type: type[PostgresDsn], url: str, expected_message: str
    ) -> None:
        """Every policy combination reports only the scheme, never userinfo or authority."""
        with pytest.raises(ValueError) as exc_info:
            dsn_type(url)

        error = exc_info.value
        assert str(error) == expected_message
        assert error.__cause__ is None
        assert error.__context__ is None
        assert_secret_absent_from_chain(error, "scheme-policy-s3cr3t")

    def test_subclass_hook_forwards_keywords_to_cooperative_bases(self) -> None:
        """Driver validation does not consume another base's class keywords."""
        received_markers: list[str] = []

        class CooperativeBase:
            def __init_subclass__(cls, marker: str = "", **kwargs: Any) -> None:
                super().__init_subclass__(**kwargs)
                received_markers.append(marker)

        class ConfigurableDsn(PostgresDsn, CooperativeBase, marker="forwarded"):
            pass

        assert received_markers == ["forwarded"]
        assert ConfigurableDsn("postgresql://localhost/db").database == "db"

    @pytest.mark.parametrize("bad_value", [1, 0, "false", None])
    def test_non_bool_allow_driver_rejected_at_subclass_definition(self, bad_value: object) -> None:
        """A non-bool knob fails at class creation, naming only its type."""
        with pytest.raises(TypeError) as exc_info:
            type("BrokenDsn", (PostgresDsn,), {"allow_driver": bad_value})

        assert str(exc_info.value) == f"allow_driver must be a bool, got {type(bad_value).__name__}"

    @pytest.mark.parametrize("bad_value", [1, 0, "false", None])
    def test_non_bool_allow_driver_mutation_fails_closed_on_plain_scheme(
        self, bad_value: object
    ) -> None:
        """A mutated knob fails before a plain `postgresql://` DSN is accepted."""

        class ConfigurableDsn(PostgresDsn):
            pass

        untyped_knob: Any = bad_value
        ConfigurableDsn.allow_driver = untyped_knob

        with pytest.raises(TypeError) as exc_info:
            ConfigurableDsn("postgresql://localhost/db")

        assert str(exc_info.value) == f"allow_driver must be a bool, got {type(bad_value).__name__}"

    def test_non_bool_allow_driver_mutation_masks_coercion_error(self) -> None:
        """A mutated knob fails closed through config loading without leaking credentials."""
        secret = "driver-policy-s3cr3t"

        class ConfigurableDsn(PostgresDsn):
            pass

        untyped_knob: Any = "false"
        ConfigurableDsn.allow_driver = untyped_knob

        class Config(DotEnvConfig):
            database_url: ConfigurableDsn = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": f"postgresql://dbuser:{secret}@localhost/db"})

        error = exc_info.value
        assert error.error_msg == "Invalid ConfigurableDsn value"
        assert error.__cause__ is None
        assert error.__context__ is None
        assert_secret_absent_from_chain(error, secret)


class TestPostgresDatabaseDecoding:
    """Test that the database name in the path is percent-decoded."""

    @pytest.mark.parametrize(
        ("url", "expected_database"),
        [
            pytest.param(
                "postgresql://localhost/my%20db",
                "my db",
                id="single-host",
            ),
            pytest.param(
                "postgresql://localhost/my%2520db",
                "my%20db",
                id="single-host-decodes-once",
            ),
            pytest.param(
                "postgresql://localhost/my+db",
                "my+db",
                id="single-host-plus-stays-literal",
            ),
            pytest.param(
                "postgresql://localhost/a%2Fb",
                "a/b",
                id="single-host-encoded-slash",
            ),
            pytest.param(
                "postgresql://localhost/%2Fslashdb",
                "/slashdb",
                id="single-host-leading-encoded-slash",
            ),
            pytest.param(
                "postgresql://h1:5432,h2:5433/my%20db",
                "my db",
                id="multi-host",
            ),
            pytest.param(
                "postgresql://[::1],[2001:db8::1]/my%20db",
                "my db",
                id="ipv6-multi-host",
            ),
            pytest.param(
                "postgresql+asyncpg://localhost/my%20db",
                "my db",
                id="driver-qualified",
            ),
            pytest.param(
                "postgresql:///my%20db?host=/var/run/postgresql",
                "my db",
                id="query-endpoint",
            ),
            pytest.param(
                "postgresql://localhost/my%ZZdb",
                "my%ZZdb",
                id="lenient-malformed-escape",
            ),
            pytest.param(
                "postgresql://localhost/my%FFdb",
                "my\ufffddb",
                id="lenient-invalid-utf8",
            ),
        ],
    )
    def test_database_is_decoded(self, url: str, expected_database: str) -> None:
        """Percent-escapes in the path decode once, after the leading slash is stripped."""
        dsn = PostgresDsn(url)

        assert dsn.database == expected_database
        assert str(dsn) == url

    def test_decoded_database_keeps_wire_level_representations(self) -> None:
        """The raw URL and redacted repr keep their percent-encoded components."""
        url = "postgresql://user%40x:p%40ss@localhost/my%20db"
        dsn = PostgresDsn(url)

        assert dsn.database == "my db"
        assert dsn.parsed.path == "/my%20db"
        assert str(dsn) == url
        assert repr(dsn) == repr("postgresql://user%40x:***@localhost/my%20db")

    @pytest.mark.parametrize(
        ("url", "expected_database"),
        [
            pytest.param("postgresql://localhost", "", id="empty-path"),
            pytest.param("postgresql://localhost/", "", id="bare-slash"),
        ],
    )
    def test_empty_database_stays_empty(self, url: str, expected_database: str) -> None:
        """An empty path or a bare ``/`` is an empty database name."""
        assert PostgresDsn(url).database == expected_database


class TestRedisDsn:
    """Test RedisDsn type."""

    def test_redis_dsn_valid(self) -> None:
        """Test valid Redis DSN."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://localhost:6379/0"})
        assert isinstance(config.redis_url, RedisDsn)
        assert config.redis_url.scheme == "redis"
        assert config.redis_url.host == "localhost"
        assert config.redis_url.port == 6379
        assert config.redis_url.database == 0

    def test_redis_dsn_with_password(self) -> None:
        """Test Redis DSN with password."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://:mypassword@localhost/1"})
        assert config.redis_url.password == "mypassword"
        assert config.redis_url.database == 1
        assert config.redis_url.port == 6379  # Default port

    def test_redis_dsn_ssl(self) -> None:
        """Test Redis DSN with SSL (rediss://)."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "rediss://localhost:6380/0"})
        assert config.redis_url.scheme == "rediss"
        assert config.redis_url.port == 6380

    def test_redis_dsn_no_database(self) -> None:
        """Test Redis DSN without database number."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://localhost"})
        assert config.redis_url.database == 0  # Default database

    def test_redis_dsn_invalid_scheme(self) -> None:
        """Test Redis DSN with invalid scheme."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"REDIS_URL": "http://localhost"})

        assert "URL scheme must be redis or rediss" in str(exc_info.value)

    def test_redis_dsn_invalid_database_number(self) -> None:
        """Test Redis DSN with invalid database number."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        # Should default to 0 for invalid database number
        config = Config.load_from_dict({"REDIS_URL": "redis://localhost/abc"})
        assert config.redis_url.database == 0

    def test_redis_dsn_subclass_default_port_override(self) -> None:
        """A subclass override sets the port used when the URL omits one."""

        class AlternatePortRedisDsn(RedisDsn):
            default_port = 6380

        assert AlternatePortRedisDsn("redis://localhost/0").port == 6380

    def test_redis_dsn_subclass_without_default_port_falls_back_to_6379(self) -> None:
        """Unsetting `default_port` still reports Redis's 6379, never `None`."""

        class UnsetPortRedisDsn(RedisDsn):
            default_port = None

        assert UnsetPortRedisDsn("redis://localhost/0").port == 6379


class TestQueryParams:
    """BaseDsn.query_params exposes a deeply immutable parsed query view."""

    @pytest.mark.parametrize(
        ("dsn_type", "url", "expected"),
        [
            pytest.param(HttpUrl, "https://example.test/path", {}, id="empty"),
            pytest.param(
                HttpUrl,
                "https://example.test/path?token=abc",
                {"token": ("abc",)},
                id="single",
            ),
            pytest.param(
                HttpUrl,
                "https://example.test/path?k=v&k=w",
                {"k": ("v", "w")},
                id="repeated",
            ),
            pytest.param(
                HttpUrl,
                "https://example.test/path?flag=&k=v",
                {"flag": ("",), "k": ("v",)},
                id="blank-value",
            ),
            pytest.param(
                HttpUrl,
                "https://example.test/path?name=a%20b&sym=%2B&plus=a+b",
                {"name": ("a b",), "sym": ("+",), "plus": ("a b",)},
                id="percent-encoded",
            ),
            pytest.param(RedisDsn, "redis://localhost/0?db=1", {"db": ("1",)}, id="redis"),
            pytest.param(
                PostgresDsn,
                "postgresql://localhost/db?sslmode=require",
                {"sslmode": ("require",)},
                id="postgres",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql+asyncpg://localhost/db?ssl=require",
                {"ssl": ("require",)},
                id="postgres-driver",
            ),
            pytest.param(
                CustomDsn,
                "custom://example.test/path?a=1&a=2",
                {"a": ("1", "2")},
                id="custom-subclass",
            ),
        ],
    )
    def test_query_params_parsed(
        self, dsn_type: type[BaseDsn], url: str, expected: dict[str, tuple[str, ...]]
    ) -> None:
        """Query parameters are decoded with repeated and blank values preserved."""
        assert dsn_type(url).query_params == expected

    def test_query_params_are_deeply_immutable(self) -> None:
        """Neither the mapping nor its value tuples can be mutated."""
        params = HttpUrl("https://example.test/path?k=v&k=w&flag=").query_params

        assert params["k"] == ("v", "w")
        assert params["flag"] == ("",)

        mutation_target: Any = params
        with pytest.raises(TypeError):
            mutation_target["k"] = ("mutated",)


class TestCustomDsnSubclass:
    """A user-defined BaseDsn subclass is a first-class config field type."""

    def test_custom_dsn_loads_from_environment(self) -> None:
        """Custom DSN subclasses coerce like the built-in DSN types."""

        class Config(DotEnvConfig):
            endpoint: CustomDsn = Field()

        config = Config.load_from_dict(
            {"ENDPOINT": "custom://user:pass@example.test:8080/app?mode=ro"}
        )

        assert isinstance(config.endpoint, CustomDsn)
        assert config.endpoint.scheme == "custom"
        assert config.endpoint.host == "example.test"
        assert config.endpoint.port == 8080
        assert config.endpoint.password == "pass"
        assert config.endpoint.query_params == {"mode": ("ro",)}

    def test_pep695_alias_to_custom_dsn_coerces_and_masks_as_sensitive(self) -> None:
        """A PEP 695 alias to a custom BaseDsn subclass stays sensitive and coerces cleanly."""
        assert is_sensitive_type(AliasedCustomDsn) is True
        assert contains_sensitive_type(AliasedCustomDsn) is True
        assert contains_sensitive_type(list[AliasedCustomDsn]) is True

        class Config(DotEnvConfig):
            endpoint: AliasedCustomDsn = Field()

        config = Config.load_from_dict(
            {"ENDPOINT": "custom://user:hunter2-dsn@example.test:8080/app?mode=ro"}
        )
        assert isinstance(config.endpoint, CustomDsn)
        assert config.endpoint.password == "hunter2-dsn"
        assert "hunter2-dsn" not in repr(config)

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"ENDPOINT": "https://user:hunter2-dsn@example.test/app"})

        err = exc_info.value
        assert err.error_msg == "Invalid CustomDsn value"
        assert err.value == SecretStr("**********")
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2-dsn")


class TestUrlDsnProperties:
    """Test URL/DSN property access."""

    @pytest.mark.parametrize(
        ("dsn_type", "url", "expected"),
        [
            pytest.param(
                PostgresDsn, "postgresql://user@localhost:5432/db", None, id="postgres-absent"
            ),
            pytest.param(
                PostgresDsn, "postgresql://user:@localhost:5432/db", "", id="postgres-empty"
            ),
            pytest.param(
                PostgresDsn,
                "postgresql://:@localhost:5432/db",
                "",
                id="postgres-empty-user-and-password",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql://user:p%40ss@localhost:5432/db",
                "p@ss",
                id="postgres-percent-encoded",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql://user:@h1:5432,h2:5433/db",
                "",
                id="postgres-multi-host-empty",
            ),
            pytest.param(RedisDsn, "redis://cache:6379/0", None, id="redis-absent"),
            pytest.param(RedisDsn, "redis://:@cache:6379/0", "", id="redis-empty"),
            pytest.param(HttpUrl, "https://user@api.example.com/v1", None, id="http-absent"),
            pytest.param(HttpUrl, "https://user:@api.example.com/v1", "", id="http-empty"),
            pytest.param(CustomDsn, "custom://user@host/path", None, id="base-subclass-absent"),
            pytest.param(CustomDsn, "custom://user:@host/path", "", id="base-subclass-empty"),
        ],
    )
    def test_password_distinguishes_absent_from_explicitly_empty(
        self, dsn_type: type[BaseDsn], url: str, expected: str | None
    ) -> None:
        """An explicit ``user:@host`` password is ``""``, not a missing one."""

        dsn = dsn_type(url)

        assert dsn.password == expected

    def test_explicit_zero_port_is_preserved(self) -> None:
        """An explicit :0 is a real port, not a missing one."""

        class Config(DotEnvConfig):
            db: PostgresDsn = Field()
            cache: RedisDsn = Field()
            api: HttpUrl = Field()

        config = Config.load_from_dict(
            {
                "DB": "postgresql://host:0/db",
                "CACHE": "redis://host:0/0",
                "API": "http://host:0/x",
            }
        )

        assert config.db.port == 0
        assert config.cache.port == 0
        assert config.api.port == 0

    def test_url_properties_immutable(self) -> None:
        """Test that URL properties are read-only."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        config = Config.load_from_dict({"API_URL": "https://api.example.com:8080/v1"})

        # These should all work without errors
        assert config.api_url.scheme == "https"
        assert config.api_url.host == "api.example.com"
        assert config.api_url.port == 8080
        assert config.api_url.path == "/v1"

    def test_postgres_database_extraction(self) -> None:
        """Test database name extraction from path."""

        class Config(DotEnvConfig):
            db1: PostgresDsn = Field()
            db2: PostgresDsn = Field()

        config = Config.load_from_dict(
            {
                "DB1": "postgresql://localhost/mydb",
                "DB2": "postgresql://localhost/",
            }
        )

        assert config.db1.database == "mydb"
        assert config.db2.database == ""

    def test_redis_database_extraction(self) -> None:
        """Test database number extraction from path."""

        class Config(DotEnvConfig):
            redis1: RedisDsn = Field()
            redis2: RedisDsn = Field()
            redis3: RedisDsn = Field()

        config = Config.load_from_dict(
            {
                "REDIS1": "redis://localhost/5",
                "REDIS2": "redis://localhost/",
                "REDIS3": "redis://localhost",
            }
        )

        assert config.redis1.database == 5
        assert config.redis2.database == 0
        assert config.redis3.database == 0

    @pytest.mark.parametrize(
        ("dsn_type", "url", "expected"),
        [
            (HttpUrl, "https://api.example.com/v1#section-1", "section-1"),
            (HttpUrl, "https://api.example.com/v1", ""),
            (HttpUrl, "https://api.example.com/v1#", ""),
            (HttpUrl, "https://api.example.com/v1#a;b=c", "a;b=c"),
            (HttpUrl, "https://api.example.com/v1#a%3Bb", "a%3Bb"),
            (PostgresDsn, "postgresql://localhost:5432/db#section-1", "section-1"),
            (PostgresDsn, "postgresql://[::1],[2001:db8::1]/db#section-1", "section-1"),
            (PostgresDsn, "postgresql://localhost:5432/db", ""),
            (PostgresDsn, "postgresql://localhost:5432/db#", ""),
            (RedisDsn, "redis://localhost:6379/0#section-1", "section-1"),
            (RedisDsn, "redis://localhost:6379/0", ""),
            (RedisDsn, "redis://localhost:6379/0#", ""),
            (CustomDsn, "custom://host/path#section-1", "section-1"),
            (CustomDsn, "custom://host/path", ""),
            (CustomDsn, "custom://host/path#", ""),
        ],
        ids=[
            "http-fragment",
            "http-absent",
            "http-bare-hash",
            "http-semicolon",
            "http-percent-encoded",
            "postgres-fragment",
            "postgres-ipv6-multi-host-fragment",
            "postgres-absent",
            "postgres-bare-hash",
            "redis-fragment",
            "redis-absent",
            "redis-bare-hash",
            "base-subclass-fragment",
            "base-subclass-absent",
            "base-subclass-bare-hash",
        ],
    )
    def test_fragment_is_the_raw_fragment_without_hash(
        self, dsn_type: type[BaseDsn], url: str, expected: str
    ) -> None:
        """`.fragment` is the wire-level fragment, `""` when absent or bare `#`."""
        dsn = dsn_type(url)

        assert dsn.fragment == expected

    def test_fragment_is_read_only(self) -> None:
        """The property has no setter, so a DSN's fragment cannot be reassigned."""
        dsn = HttpUrl("https://api.example.com/v1#section")

        with pytest.raises(AttributeError):
            # Bypasses a static "cannot assign to read-only property" error so the
            # test exercises the runtime descriptor contract other code sees.
            object.__setattr__(dsn, "fragment", "other")

        assert dsn.fragment == "section"


class TestSingleHostEnforcement:
    """HttpUrl and RedisDsn stay single-host while PostgresDsn accepts a list."""

    @pytest.mark.parametrize(
        ("dsn_type", "url", "message"),
        [
            (HttpUrl, "http://h1,h2/path", "malformed"),
            (HttpUrl, "http://h1:8080,h2:8081/path", "malformed"),
            (HttpUrl, "http://user:pass@/path", "must have a host"),
            (HttpUrl, "http:///path?host=example.com", "must have a host"),
            (RedisDsn, "redis://h1,h2/0", "malformed"),
            (RedisDsn, "redis://h1:6379,h2:6380/0", "malformed"),
            (RedisDsn, "redis://:6379/0", "must have a host"),
            (RedisDsn, "redis:///0?host=localhost", "must have a host"),
        ],
        ids=[
            "http-host-list",
            "http-host-list-with-ports",
            "http-empty-hostname",
            "http-query-host",
            "redis-host-list",
            "redis-host-list-with-ports",
            "redis-empty-hostname",
            "redis-query-host",
        ],
    )
    def test_multi_host_or_empty_hostname_rejected(
        self, dsn_type: type[HttpUrl] | type[RedisDsn], url: str, message: str
    ) -> None:
        with pytest.raises(ValueError, match=message) as exc_info:
            dsn_type(url)

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_comma_in_userinfo_is_not_a_host_list(self) -> None:
        """Commas are legal in the userinfo, so only the host part is checked."""
        assert HttpUrl("http://u,1:p,w@example.com/path").host == "example.com"

    @pytest.mark.parametrize(
        ("dsn_type", "url"),
        [
            (HttpUrl, "http://host;params"),
            (HttpUrl, "http://host;other:80/path"),
            (HttpUrl, "http://host:80;other/path"),
            (RedisDsn, "redis://host;params/0"),
            (RedisDsn, "redis://host;other:6379/0"),
            (RedisDsn, "redis://host:6379;other/0"),
            (CustomDsn, "custom://host;params/path"),
            (CustomDsn, "custom://host;other:80/path"),
            (CustomDsn, "custom://host:80;other/path"),
            (HttpUrl, "http://user:s3cr3t-pw@host;params/path"),
            (RedisDsn, "redis://user:s3cr3t-pw@host;other:6379/0"),
            (CustomDsn, "custom://user:s3cr3t-pw@host:80;other/path"),
        ],
        ids=[
            "http-params",
            "http-params-then-port",
            "http-port-then-params",
            "redis-params",
            "redis-params-then-port",
            "redis-port-then-params",
            "base-subclass-params",
            "base-subclass-params-then-port",
            "base-subclass-port-then-params",
            "http-credentials",
            "redis-credentials",
            "base-subclass-credentials",
        ],
    )
    def test_semicolon_in_authority_hostlist_rejected(
        self, dsn_type: type[BaseDsn], url: str
    ) -> None:
        """A `;` in the host and port segment is authority confusion, not data."""
        with pytest.raises(ValueError) as exc_info:
            dsn_type(url)

        assert str(exc_info.value) == "URL is malformed"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert_secret_absent_from_chain(exc_info.value, "s3cr3t-pw")

    def test_semicolon_outside_authority_is_data(self) -> None:
        """`;` stays data in userinfo, path, query, fragment, and an encoded host."""
        http = HttpUrl("http://u:p;w@host/v1;a=1?q=a;b#f;g")
        assert (http.username, http.password) == ("u", "p;w")
        assert http.host == "host"
        assert http.path == "/v1"
        assert http.parsed.params == "a=1"
        assert http.query == "q=a;b"
        assert http.fragment == "f;g"

        encoded_host = HttpUrl("http://host%3Bparams/v1")
        assert encoded_host.host == "host%3Bparams"

        redis = RedisDsn("redis://:p;w@host:6379/0?q=a;b#f;g")
        assert redis.password == "p;w"
        assert redis.host == "host"
        assert redis.query == "q=a;b"
        assert redis.fragment == "f;g"

        custom = CustomDsn("custom://u:p;w@host:80/path;a=1?q=a;b#f;g")
        assert custom.password == "p;w"
        assert custom.host == "host"
        assert custom.path == "/path;a=1"
        assert custom.query == "q=a;b"
        assert custom.fragment == "f;g"

    def test_semicolon_authority_rejected_through_load(self) -> None:
        """A semicolon authority fails coercion with the password masked."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        with pytest.raises(TypeCoercionError, match="malformed") as exc_info:
            Config.load_from_dict({"API_URL": "http://user:s3cr3t-pw@host;params/path"})

        assert exc_info.value.error_msg == "URL is malformed"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert_secret_absent_from_chain(exc_info.value, "s3cr3t-pw")

    def test_multi_host_value_rejected_through_load(self) -> None:
        """A multi-host HTTP value fails coercion, not just direct construction."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        with pytest.raises(TypeCoercionError, match="malformed"):
            Config.load_from_dict({"API_URL": "http://h1,h2/path"})

    @pytest.mark.parametrize(
        ("dsn_type", "url"),
        [
            (HttpUrl, "http://[::1"),
            (RedisDsn, "redis://[::1:6379/0"),
            (HttpUrl, "http://exa\nmple.com/"),
            (RedisDsn, "redis://ho\nst/0"),
        ],
        ids=[
            "http-unterminated-bracket",
            "redis-unterminated-bracket",
            "http-control-character-in-host",
            "redis-control-character-in-host",
        ],
    )
    def test_malformed_authority_rejected(
        self, dsn_type: type[HttpUrl] | type[RedisDsn], url: str
    ) -> None:
        """Unparseable URLs and control characters in the host fail at construction."""
        with pytest.raises(ValueError, match="malformed") as exc_info:
            dsn_type(url)

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @pytest.mark.parametrize(
        ("dsn_type", "url"),
        [
            (HttpUrl, "http://example.com:notaport/path"),
            (RedisDsn, "redis://localhost:99999/0"),
        ],
        ids=["http-non-numeric-port", "redis-port-out-of-range"],
    )
    def test_invalid_port_rejected(
        self, dsn_type: type[HttpUrl] | type[RedisDsn], url: str
    ) -> None:
        """Single-host DSNs reject invalid ports with a sanitized ValueError."""
        with pytest.raises(ValueError, match="invalid port") as exc_info:
            dsn_type(url)

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None


class TestUnsafeUrlCharacters:
    """Every DSN type fails closed on whitespace and ASCII control characters."""

    @staticmethod
    def _assert_malformed_dsn(dsn_type: type[BaseDsn], url: str) -> ValueError:
        with pytest.raises(ValueError, match="malformed") as exc_info:
            dsn_type(url)

        error = exc_info.value
        assert str(error) == "URL is malformed"
        assert error.__cause__ is None
        assert error.__context__ is None
        return error

    @pytest.mark.parametrize(
        ("dsn_type", "url"),
        [
            (HttpUrl, " http://example.test"),
            (HttpUrl, "http://example.test "),
            (HttpUrl, "\u00a0http://example.test"),
            (HttpUrl, "http://example.test\u2000"),
            (RedisDsn, " redis://localhost/0"),
            (RedisDsn, "redis://localhost/0 "),
            (RedisDsn, "\x85redis://localhost/0"),
            (PostgresDsn, " postgresql://localhost/db"),
            (PostgresDsn, "postgresql://localhost/db "),
            (PostgresDsn, "\u00a0postgresql://localhost/db"),
            (CustomDsn, " custom://example.test"),
            (CustomDsn, "custom://example.test "),
        ],
        ids=[
            "http-leading-space",
            "http-trailing-space",
            "http-leading-nbsp",
            "http-trailing-en-quad",
            "redis-leading-space",
            "redis-trailing-space",
            "redis-leading-next-line",
            "postgres-leading-space",
            "postgres-trailing-space",
            "postgres-leading-nbsp",
            "custom-leading-space",
            "custom-trailing-space",
        ],
    )
    def test_surrounding_whitespace_rejected(self, dsn_type: type[BaseDsn], url: str) -> None:
        """Leading and trailing ASCII or Unicode whitespace fails before parsing."""
        self._assert_malformed_dsn(dsn_type, url)

    @pytest.mark.parametrize(
        ("dsn_type", "url"),
        [
            (HttpUrl, "\x00http://example.test"),
            (HttpUrl, "ht\ttp://example.test"),
            (HttpUrl, "http://user:pa\x01ss@example.test"),
            (HttpUrl, "http://example.test/pa\x00th"),
            (HttpUrl, "http://example.test/?q=a\x01b"),
            (HttpUrl, "http://example.test/#frag\x7f"),
            (HttpUrl, "http://example.test/path\r\nX-Injected: 1"),
            (RedisDsn, "redis://localhost/0\r\nFLUSHALL"),
            (RedisDsn, "redis://localhost:6379/\x000"),
            (PostgresDsn, "postgresql://us\ter:pass@localhost/db"),
            (PostgresDsn, "postgresql://localhost/db?sslmode=requi\x01re"),
            (PostgresDsn, "postgresql://localhost/db#frag\x00"),
            (PostgresDsn, "postgresql://localhost/db\x7f"),
            (CustomDsn, "custom://user:p\x7fw@example.test"),
            (CustomDsn, "custom://example.test/pa\rth"),
        ],
        ids=[
            "http-leading-nul",
            "http-tab-in-scheme",
            "http-control-in-userinfo",
            "http-control-in-path",
            "http-control-in-query",
            "http-del-in-fragment",
            "http-crlf-header-injection",
            "redis-crlf-command-injection",
            "redis-nul-in-database",
            "postgres-tab-in-userinfo",
            "postgres-control-in-query",
            "postgres-nul-in-fragment",
            "postgres-del-in-path",
            "custom-del-in-userinfo",
            "custom-cr-in-path",
        ],
    )
    def test_control_characters_rejected_in_every_component(
        self, dsn_type: type[BaseDsn], url: str
    ) -> None:
        """C0/DEL control characters anywhere in the raw value fail before parsing."""
        self._assert_malformed_dsn(dsn_type, url)

    @pytest.mark.parametrize(
        ("dsn_type", "url"),
        [
            (HttpUrl, "http://exa mple.test"),
            (HttpUrl, "http://example.test: 80"),
            (HttpUrl, "http://example.test :80"),
            (HttpUrl, "http://exa\u00a0mple.test"),
            (RedisDsn, "redis://local host:6379/0"),
            (RedisDsn, "redis://localhost: 6379/0"),
            (RedisDsn, "redis://local\u00a0host:6379/0"),
            (PostgresDsn, "postgresql://local host/db"),
            (PostgresDsn, "postgresql://localhost: 5432/db"),
            (PostgresDsn, "postgresql://local\u00a0host/db"),
            (CustomDsn, "custom://exa mple.test"),
            (CustomDsn, "custom://example.test: 80"),
        ],
        ids=[
            "http-space-in-host",
            "http-space-in-port",
            "http-space-before-port",
            "http-nbsp-in-host",
            "redis-space-in-host",
            "redis-space-in-port",
            "redis-nbsp-in-host",
            "postgres-space-in-host",
            "postgres-space-in-port",
            "postgres-nbsp-in-host",
            "custom-space-in-host",
            "custom-space-in-port",
        ],
    )
    def test_whitespace_in_host_or_port_rejected(self, dsn_type: type[BaseDsn], url: str) -> None:
        """Whitespace inside the host/port segment is malformed on every DSN type."""
        self._assert_malformed_dsn(dsn_type, url)

    @pytest.mark.parametrize(
        "dsn_type",
        [HttpUrl, PostgresDsn, RedisDsn, CustomDsn],
        ids=["http", "postgres", "redis", "custom"],
    )
    def test_empty_value_keeps_missing_scheme_error(self, dsn_type: type[BaseDsn]) -> None:
        """The empty string is not unsafe, so it keeps the missing-scheme error."""
        with pytest.raises(ValueError, match=r"URL must have a scheme") as exc_info:
            dsn_type("")

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_bare_base_dsn_missing_scheme_error_names_no_scheme(self) -> None:
        """Bare BaseDsn accepts any scheme, so its missing-scheme error names none."""
        with pytest.raises(ValueError) as exc_info:
            BaseDsn("example.test/path")

        assert str(exc_info.value) == "URL must have a scheme"

    def test_bare_base_dsn_rejects_malformed_scheme_token(self) -> None:
        """Bare BaseDsn rejects a scheme:// token that urllib.parse could not parse."""
        with pytest.raises(ValueError) as exc_info:
            BaseDsn("foo_bar://user:s3cr3t-pw@example.test/path")

        assert str(exc_info.value) == "Invalid URL scheme: foo_bar"
        assert_secret_absent_from_chain(exc_info.value, "s3cr3t-pw")

    def test_http_url_rejects_malformed_scheme_token(self) -> None:
        """HttpUrl reports an unparseable scheme:// token as an invalid scheme."""
        with pytest.raises(ValueError) as exc_info:
            HttpUrl("http_s://user:s3cr3t-pw@example.test/path")

        assert str(exc_info.value) == "URL scheme must be http or https, got: http_s"
        assert_secret_absent_from_chain(exc_info.value, "s3cr3t-pw")

    @pytest.mark.parametrize(
        ("dsn_type", "url"),
        [
            (HttpUrl, " https://user:super-secret@example.test"),
            (HttpUrl, "https://user:super-secret@exa mple.test"),
            (RedisDsn, "redis://:super-secret@localhost/0\r\nFLUSHALL"),
            (PostgresDsn, "postgresql://dbuser:super-secret@local host/appdb"),
            (PostgresDsn, " postgresql://dbuser:super-secret@localhost/appdb"),
            (CustomDsn, "custom://user:super-secret@example.test\x7f"),
        ],
        ids=[
            "http-surrounding-whitespace",
            "http-host-whitespace",
            "redis-crlf-injection",
            "postgres-host-whitespace",
            "postgres-surrounding-whitespace",
            "custom-del",
        ],
    )
    def test_rejection_never_exposes_embedded_password(
        self, dsn_type: type[BaseDsn], url: str
    ) -> None:
        """A rejected URL never leaks its password or chains the original error."""
        error = self._assert_malformed_dsn(dsn_type, url)
        assert "super-secret" not in str(error)

    @pytest.mark.parametrize(
        ("dsn_type", "url"),
        [
            (HttpUrl, "http://user:my pass@example.test"),
            (RedisDsn, "redis://:my pass@localhost/0"),
            (PostgresDsn, "postgresql://dbuser:my pass@[::1],[2001:db8::1]/appdb"),
            (CustomDsn, "custom://user:my pass@example.test"),
        ],
        ids=["http", "redis", "postgres-multi-host", "custom"],
    )
    def test_space_in_userinfo_password_remains_accepted(
        self, dsn_type: type[BaseDsn], url: str
    ) -> None:
        """Host/port whitespace rejection must not touch a password with spaces."""
        dsn = dsn_type(url)

        assert dsn.password == "my pass"
        assert str(dsn) == url

    @pytest.mark.parametrize(
        ("dsn_type", "url", "expected_path", "expected_query"),
        [
            (HttpUrl, "http://example.test/pa th", "/pa th", ""),
            (HttpUrl, "http://example.test/search?q=hello world", "/search", "q=hello world"),
            (
                PostgresDsn,
                "postgresql://localhost/db?application_name=my app",
                "/db",
                "application_name=my app",
            ),
            (
                PostgresDsn,
                "postgresql://localhost/db?options=-c search_path=a b",
                "/db",
                "options=-c search_path=a b",
            ),
        ],
        ids=[
            "http-path-space",
            "http-query-space",
            "postgres-application-name-space",
            "postgres-options-space",
        ],
    )
    def test_interior_space_in_path_or_query_remains_accepted(
        self,
        dsn_type: type[BaseDsn],
        url: str,
        expected_path: str,
        expected_query: str,
    ) -> None:
        """Interior spaces in path or non-endpoint query values remain accepted."""
        dsn = dsn_type(url)

        assert dsn.path == expected_path
        assert dsn.query == expected_query
        assert str(dsn) == url

    def test_interior_space_in_postgres_query_loads_through_config(self) -> None:
        """PostgresDsn with interior query spaces loads through DotEnvConfig."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        config = Config.load_from_dict(
            {"DATABASE_URL": "postgresql://localhost/db?application_name=my app"}
        )

        assert config.database_url.query == "application_name=my app"

    def test_unstripped_surrounding_whitespace_fails_coercion_without_exposing_password(
        self,
    ) -> None:
        """A DSN field without stripping reports the malformed value, password masked."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field(strip=False)

        with pytest.raises(TypeCoercionError, match="malformed") as exc_info:
            Config.load_from_dict({"API_URL": " https://user:super-secret@example.test "})

        error = exc_info.value
        assert error.error_msg == "URL is malformed"
        assert "super-secret" not in str(error)
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_field_strip_removes_surrounding_whitespace_before_validation(self) -> None:
        """Field(strip=True) trims a padded DSN before construction."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field(strip=True)

        config = Config.load_from_dict({"API_URL": " https://example.test/v1 "})

        assert config.api_url == "https://example.test/v1"

    def test_class_strip_strings_removes_surrounding_whitespace_before_validation(self) -> None:
        """strip_strings=True trims a padded DSN before construction."""

        class Config(DotEnvConfig):
            strip_strings = True

            database_url: PostgresDsn = Field()

        config = Config.load_from_dict({"DATABASE_URL": " postgresql://localhost/db "})

        assert config.database_url == "postgresql://localhost/db"

    def test_strip_does_not_rescue_whitespace_inside_the_host(self) -> None:
        """Stripping only removes the padding, never unsafe host characters."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field(strip=True)

        with pytest.raises(TypeCoercionError, match="malformed"):
            Config.load_from_dict({"API_URL": " http://exa mple.test "})
