"""Tests for URL and DSN types (HttpUrl, PostgresDsn, RedisDsn)."""

from typing import ClassVar, assert_type

import pytest

from dotenvmodel import DotEnvConfig, Field, TypeCoercionError
from dotenvmodel.types import BaseDsn, HttpUrl, PostgresDsn, RedisDsn
from tests.conftest import assert_secret_absent_from_chain


class TestHttpUrl:
    """Test HttpUrl type."""

    def test_http_url(self) -> None:
        """Test HTTP URL."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        config = Config.load_from_dict({"API_URL": "http://api.example.com/v1"})
        assert isinstance(config.api_url, HttpUrl)
        assert str(config.api_url) == "http://api.example.com/v1"

    def test_https_url(self) -> None:
        """Test HTTPS URL."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        config = Config.load_from_dict({"API_URL": "https://api.example.com/v1"})
        assert config.api_url.scheme == "https"
        assert config.api_url.host == "api.example.com"
        assert config.api_url.path == "/v1"

    def test_http_url_with_port(self) -> None:
        """Test HTTP URL with custom port."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        config = Config.load_from_dict({"API_URL": "http://localhost:8080/api"})
        assert config.api_url.host == "localhost"
        assert config.api_url.port == 8080
        assert config.api_url.path == "/api"

    def test_http_url_with_query(self) -> None:
        """Test HTTP URL with query parameters."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        config = Config.load_from_dict({"API_URL": "https://api.example.com/search?q=test"})
        assert config.api_url.query == "q=test"

    def test_http_url_invalid_scheme(self) -> None:
        """Test HTTP URL with invalid scheme."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"API_URL": "ftp://example.com"})

        assert "http or https" in str(exc_info.value).lower()

    def test_http_url_no_scheme(self) -> None:
        """Test HTTP URL without scheme."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"API_URL": "example.com"})

    def test_http_url_no_host(self) -> None:
        """Test HTTP URL without host."""

        class Config(DotEnvConfig):
            api_url: HttpUrl = Field()

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"API_URL": "http://"})


class TestPostgresDsn:
    """Test PostgresDsn type."""

    def test_postgres_dsn(self) -> None:
        """Test PostgreSQL DSN."""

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
        """Test PostgreSQL DSN with 'postgres' scheme."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        config = Config.load_from_dict({"DATABASE_URL": "postgres://localhost/mydb"})
        assert config.database_url.scheme == "postgres"
        assert config.database_url.database == "mydb"

    def test_postgres_dsn_default_port(self) -> None:
        """Test PostgreSQL DSN default port."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        config = Config.load_from_dict({"DATABASE_URL": "postgresql://localhost/mydb"})
        assert config.database_url.port == 5432  # Default PostgreSQL port

    def test_postgres_dsn_no_database(self) -> None:
        """Test PostgreSQL DSN without database."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        config = Config.load_from_dict({"DATABASE_URL": "postgresql://localhost"})
        assert config.database_url.database == ""

    def test_postgres_dsn_with_query(self) -> None:
        """Test PostgreSQL DSN with query parameters."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        config = Config.load_from_dict(
            {"DATABASE_URL": "postgresql://localhost/mydb?sslmode=require"}
        )
        assert config.database_url.query == "sslmode=require"

    def test_postgres_dsn_invalid_scheme(self) -> None:
        """Test PostgreSQL DSN with invalid scheme."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": "mysql://localhost/mydb"})

        assert "postgresql or postgres" in str(exc_info.value).lower()


class TestRedisDsn:
    """Test RedisDsn type."""

    def test_redis_dsn(self) -> None:
        """Test Redis DSN."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://localhost:6379/0"})
        assert isinstance(config.redis_url, RedisDsn)
        assert config.redis_url.scheme == "redis"
        assert config.redis_url.host == "localhost"
        assert config.redis_url.port == 6379
        assert config.redis_url.database == 0

    def test_redis_dsn_with_auth(self) -> None:
        """Test Redis DSN with authentication."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://:password@localhost:6379/0"})
        assert config.redis_url.password == "password"

    def test_redis_dsn_ssl(self) -> None:
        """Test Redis DSN with SSL (rediss://)."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "rediss://localhost:6380/0"})
        assert config.redis_url.scheme == "rediss"

    def test_redis_dsn_default_port(self) -> None:
        """Test Redis DSN default port."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://localhost"})
        assert config.redis_url.port == 6379  # Default Redis port

    def test_redis_dsn_no_database(self) -> None:
        """Test Redis DSN without database number."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://localhost:6379"})
        assert config.redis_url.database == 0  # Default to database 0

    def test_redis_dsn_database_number(self) -> None:
        """Test Redis DSN with different database numbers."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://localhost:6379/5"})
        assert config.redis_url.database == 5

    def test_redis_dsn_invalid_scheme(self) -> None:
        """Test Redis DSN with invalid scheme."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"REDIS_URL": "http://localhost:6379"})

        assert "redis or rediss" in str(exc_info.value).lower()


class TestUrlProperties:
    """Test URL/DSN property access."""

    def test_url_parsed_property(self) -> None:
        """Test that parsed property returns ParseResult."""

        class Config(DotEnvConfig):
            url: HttpUrl = Field()

        config = Config.load_from_dict({"URL": "https://example.com:8080/path?q=1"})
        parsed = config.url.parsed

        assert parsed.scheme == "https"
        assert parsed.netloc == "example.com:8080"
        assert parsed.path == "/path"
        assert parsed.query == "q=1"

    def test_url_username_password(self) -> None:
        """Test username and password extraction."""

        class Config(DotEnvConfig):
            db_url: PostgresDsn = Field()

        config = Config.load_from_dict({"DB_URL": "postgresql://myuser:mypass@localhost/db"})
        assert config.db_url.username == "myuser"
        assert config.db_url.password == "mypass"

    def test_url_no_username_password(self) -> None:
        """Test URL without username/password."""

        class Config(DotEnvConfig):
            url: HttpUrl = Field()

        config = Config.load_from_dict({"URL": "https://example.com"})
        assert config.url.username is None
        assert config.url.password is None

    def test_fragment_property_from_loaded_config(self) -> None:
        """A DSN loaded into a config exposes its raw fragment."""

        class Config(DotEnvConfig):
            url: HttpUrl = Field()

        config = Config.load_from_dict({"URL": "https://example.com/path?q=1#section"})
        assert config.url.query == "q=1"
        assert config.url.fragment == "section"

    def test_multi_host_parsed_exposes_url_components(self) -> None:
        """.parsed works on a multi-host DSN, including the IPv6 recovery form."""
        dsn = PostgresDsn("postgresql://user:pw@[::1],[2001:db8::1]/appdb?sslmode=require")

        parsed = dsn.parsed

        assert parsed.scheme == "postgresql"
        assert parsed.username == "user"
        assert parsed.password == "pw"
        assert parsed.path == "/appdb"
        assert parsed.query == "sslmode=require"
        # stdlib's .port is single-host-oriented; endpoints live on .hosts.
        with pytest.raises(ValueError):
            _ = parsed.port
        assert dsn.hosts == (("::1", 5432), ("2001:db8::1", 5432))
        assert dsn.database == "appdb"


class TestDsnSubclassConfiguration:
    """Custom DSN subclasses configured with ClassVar-annotated class knobs."""

    def test_annotated_subclasses_load_decoded_components(self) -> None:
        """ClassVar knobs, decoded components, and the fragment compose through config."""

        class QueueDsn(BaseDsn):
            allowed_schemes: ClassVar[tuple[str, ...]] = ("queue",)
            require_host: ClassVar[bool] = True
            default_port: ClassVar[int | None] = 7100

        class PinnedAsyncpgDsn(PostgresDsn):
            allowed_schemes: ClassVar[tuple[str, ...]] = ("postgresql+asyncpg",)
            default_port: ClassVar[int | None] = None
            allow_driver: ClassVar[bool] = False

        class Config(DotEnvConfig):
            queue_url: QueueDsn = Field()
            database_url: PinnedAsyncpgDsn = Field()

        database_url = "postgresql+asyncpg://db%40team@host;params/metrics%20db#primary"

        config = Config.load_from_dict(
            {
                "QUEUE_URL": "queue://worker%40team@broker.example/v1%20jobs#ready",
                "DATABASE_URL": database_url,
            }
        )

        assert config.queue_url.username == "worker@team"
        assert config.queue_url.port == 7100
        assert config.queue_url.fragment == "ready"

        assert config.database_url.driver == "asyncpg"
        assert config.database_url.username == "db@team"
        assert config.database_url.host == "host;params"
        assert config.database_url.database == "metrics db"
        assert config.database_url.port == 5432
        assert config.database_url.fragment == "primary"
        assert str(config.database_url) == database_url

        with pytest.raises(TypeCoercionError) as semicolon_exc:
            Config.load_from_dict(
                {
                    "QUEUE_URL": "queue://worker@broker.example;other/v1",
                    "DATABASE_URL": database_url,
                }
            )

        assert semicolon_exc.value.error_msg == "Invalid QueueDsn value"

    def test_pinned_driver_policy_rejects_implicit_driver_scheme(self) -> None:
        """A driver outside the allowlist fails closed through config loading."""

        class PinnedAsyncpgDsn(PostgresDsn):
            allowed_schemes: ClassVar[tuple[str, ...]] = ("postgresql+asyncpg",)
            allow_driver: ClassVar[bool] = False

        class Config(DotEnvConfig):
            database_url: PinnedAsyncpgDsn = Field()

        secret = "pinned-driver-s3cr3t"

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict(
                {"DATABASE_URL": f"postgresql+psycopg://dbuser:{secret}@localhost/db"}
            )

        error = exc_info.value
        assert error.error_msg == "Invalid PinnedAsyncpgDsn value"
        assert error.__cause__ is None
        assert error.__context__ is None
        assert_secret_absent_from_chain(error, secret)


class TestDsnConstructorTyping:
    """Constructor calls and public properties must keep their declared types.

    These assignments are type-checked by pyright in CI; they fail if
    BaseDsn.__new__ stops returning Self or a property's declared type drifts
    from its default-port guarantee, which is how users constructing DSNs
    directly (outside a config load) keep working type hints.
    """

    def test_constructor_returns_own_type(self) -> None:
        """Test that each DSN constructor infers as its own class."""

        http: HttpUrl = HttpUrl("http://api.example.com")
        postgres: PostgresDsn = PostgresDsn("postgresql://localhost:5432/db")
        redis: RedisDsn = RedisDsn("redis://localhost:6379/0")

        assert str(http) == "http://api.example.com"
        assert str(postgres) == "postgresql://localhost:5432/db"
        assert str(redis) == "redis://localhost:6379/0"

    def test_multi_host_properties_are_publicly_typed(self) -> None:
        """hosts, host, and port keep their declared types on a multi-host DSN."""
        dsn: PostgresDsn = PostgresDsn("postgresql://primary:5432,replica:5433/db")

        hosts: tuple[tuple[str, int], ...] = dsn.hosts
        host: str = dsn.host
        port: int = dsn.port

        assert hosts == (("primary", 5432), ("replica", 5433))
        assert (host, port) == hosts[0]

    def test_port_types_match_their_default_port_guarantee(self) -> None:
        """`port` narrows to `int` exactly where a default port guarantees one."""
        http: HttpUrl = HttpUrl("http://api.example.com")
        postgres: PostgresDsn = PostgresDsn("postgresql://localhost:5432/db")
        redis: RedisDsn = RedisDsn("redis://localhost:6379/0")

        assert_type(http.port, int | None)
        assert_type(postgres.port, int)
        assert_type(redis.port, int)

    def test_username_and_database_types_match_declarations(self) -> None:
        """`username` stays `str | None` and `PostgresDsn.database` stays `str`."""
        http: HttpUrl = HttpUrl("https://user@api.example.com")
        postgres: PostgresDsn = PostgresDsn("postgresql://user@localhost:5432/db")

        assert_type(http.username, str | None)
        assert_type(postgres.username, str | None)
        assert_type(postgres.database, str)

    def test_fragment_type_is_str_on_every_dsn_type(self) -> None:
        """`fragment` is declared `str` on each built-in DSN type."""
        http: HttpUrl = HttpUrl("https://api.example.com/v1#section")
        postgres: PostgresDsn = PostgresDsn("postgresql://localhost:5432/db#section")
        redis: RedisDsn = RedisDsn("redis://localhost:6379/0#section")

        assert_type(http.fragment, str)
        assert_type(postgres.fragment, str)
        assert_type(redis.fragment, str)

        assert (http.fragment, postgres.fragment, redis.fragment) == (
            "section",
            "section",
            "section",
        )
