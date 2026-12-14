"""Tests for URL/DSN DotEnvConfig coercion, parsed-property views, and static typing."""

from typing import assert_type

import pytest

from dotenvmodel import DotEnvConfig, Field
from dotenvmodel.types import HttpUrl, PostgresDsn, RedisDsn


class TestUrlConfigCoercion:
    """Test DotEnvConfig coercion for built-in URL and DSN types."""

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

    def test_redis_dsn_with_auth(self) -> None:
        """Test Redis DSN with authentication."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://:password@localhost:6379/0"})
        assert config.redis_url.password == "password"

    def test_redis_dsn_default_port(self) -> None:
        """Test Redis DSN default port."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://localhost"})
        assert config.redis_url.port == 6379  # Default Redis port

    def test_redis_dsn_database_number(self) -> None:
        """Test Redis DSN with different database numbers."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://localhost:6379/5"})
        assert config.redis_url.database == 5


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

    def test_params_property_from_loaded_config(self) -> None:
        """A DSN loaded into a config exposes its last-segment parameters."""

        class Config(DotEnvConfig):
            url: HttpUrl = Field()

        config = Config.load_from_dict({"URL": "https://example.com/v1;a=1?q=1"})
        assert config.url.path == "/v1"
        assert config.url.params == "a=1"
        assert config.url.query == "q=1"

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

    def test_params_type_is_str_on_every_dsn_type(self) -> None:
        """`params` is declared `str` on each built-in DSN type."""
        http: HttpUrl = HttpUrl("https://api.example.com/v1;a=1")
        postgres: PostgresDsn = PostgresDsn("postgresql://localhost:5432/db;a=1")
        redis: RedisDsn = RedisDsn("redis://localhost:6379/0;a=1")

        assert_type(http.params, str)
        assert_type(postgres.params, str)
        assert_type(redis.params, str)

        assert (http.params, postgres.params, redis.params) == ("a=1", "", "")
