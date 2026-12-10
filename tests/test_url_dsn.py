"""Tests for URL and DSN types (HttpUrl, PostgresDsn, RedisDsn)."""

import pytest

from dotenvmodel import DotEnvConfig, Field, TypeCoercionError
from dotenvmodel.types import HttpUrl, PostgresDsn, RedisDsn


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
        ],
        ids=[
            "port-position",
            "port-position-colon-password-with-numeric-tail",
            "port-position-comma-tail",
            "port-position-literal-comma",
            "userinfo-and-invalid-port",
            "userinfo-and-malformed-bracket",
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


class TestUrlDsnProperties:
    """Test URL/DSN property access."""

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


class TestSingleHostEnforcement:
    """HttpUrl and RedisDsn stay single-host while PostgresDsn accepts a list."""

    @pytest.mark.parametrize(
        ("dsn_type", "url", "message"),
        [
            (HttpUrl, "http://h1,h2/path", "malformed"),
            (HttpUrl, "http://h1:8080,h2:8081/path", "malformed"),
            (HttpUrl, "http://user:pass@/path", "must have a host"),
            (RedisDsn, "redis://h1,h2/0", "malformed"),
            (RedisDsn, "redis://h1:6379,h2:6380/0", "malformed"),
            (RedisDsn, "redis://:6379/0", "must have a host"),
        ],
        ids=[
            "http-host-list",
            "http-host-list-with-ports",
            "http-empty-hostname",
            "redis-host-list",
            "redis-host-list-with-ports",
            "redis-empty-hostname",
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
