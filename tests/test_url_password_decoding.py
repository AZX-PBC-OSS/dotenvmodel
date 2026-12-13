"""Tests for percent-decoding of credentials in URL/DSN userinfo."""

import pytest

from dotenvmodel import BaseDsn, DotEnvConfig, Field
from dotenvmodel.types import HttpUrl, PostgresDsn, RedisDsn


class CustomDsn(BaseDsn):
    """Custom DSN subclass used to check inherited username decoding."""

    allowed_schemes = ("custom",)


class TestUrlPasswordDecoding:
    """Test that passwords in DSN URLs are properly decoded."""

    def test_postgres_password_with_special_chars(self) -> None:
        """Test PostgreSQL password with special characters is decoded."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        # Password with special chars: "my@pass:word/"
        config = Config.load_from_dict(
            {"DATABASE_URL": "postgresql://user%40x:my%40pass%3Aword%2F@localhost:5432/db"}
        )

        assert config.database_url.password == "my@pass:word/"
        assert config.database_url.username == "user@x"

    def test_redis_password_with_special_chars(self) -> None:
        """Test Redis password with special characters is decoded."""

        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        # Password with special chars: "redis@pass!"
        config = Config.load_from_dict({"REDIS_URL": "redis://:redis%40pass%21@localhost:6379/0"})

        assert config.redis_url.password == "redis@pass!"

    def test_postgres_password_with_slash(self) -> None:
        """Test PostgreSQL password with slash character."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        # Password: "pass/word"
        config = Config.load_from_dict(
            {"DATABASE_URL": "postgresql://user:pass%2Fword@localhost:5432/db"}
        )

        assert config.database_url.password == "pass/word"

    def test_postgres_password_with_at_sign(self) -> None:
        """Test PostgreSQL password with @ character."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        # Password: "p@ssw0rd"
        config = Config.load_from_dict(
            {"DATABASE_URL": "postgresql://user:p%40ssw0rd@localhost:5432/db"}
        )

        assert config.database_url.password == "p@ssw0rd"

    def test_postgres_no_password(self) -> None:
        """Test PostgreSQL URL without password."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        config = Config.load_from_dict({"DATABASE_URL": "postgresql://user@localhost:5432/db"})

        assert config.database_url.password is None
        assert config.database_url.username == "user"

    def test_password_with_plus_sign(self) -> None:
        """Test that a literal + in a password stays literal."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        # Password: "pass+word" (+ only means space in form encoding,
        # which urllib.parse.unquote never applies)
        config = Config.load_from_dict(
            {"DATABASE_URL": "postgresql://user:pass+word@localhost:5432/db"}
        )

        assert config.database_url.password == "pass+word"


class TestUsernameDecoding:
    """Test that usernames in URL/DSN userinfo are percent-decoded like passwords."""

    @pytest.mark.parametrize(
        ("dsn_type", "url", "expected_username"),
        [
            pytest.param(
                HttpUrl,
                "https://user%40x@api.example.com/api",
                "user@x",
                id="http-url",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql://user%2Bname:pw@localhost:5432/db",
                "user+name",
                id="postgres-single-host-encoded-plus",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql://user+name:pw@localhost:5432/db",
                "user+name",
                id="postgres-single-host-literal-plus-stays-literal",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql://user%2540:pw@localhost:5432/db",
                "user%40",
                id="postgres-single-host-decodes-once",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql://user%40x:pw@h1:5432,h2:5433/db",
                "user@x",
                id="postgres-multi-host",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql://user%40x:pw@[::1],[2001:db8::1]/db",
                "user@x",
                id="postgres-ipv6-multi-host",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql+asyncpg://user%40x:pw@localhost:5432/db",
                "user@x",
                id="postgres-driver-qualified",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql://user%40x:pw@localhost/db?host=/var/run/postgresql",
                "user@x",
                id="postgres-query-endpoint",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql://user%ZZ%FF:pw@localhost:5432/db",
                "user%ZZ\ufffd",
                id="postgres-lenient-malformed-escapes",
            ),
            pytest.param(
                RedisDsn,
                "redis://user%40x:pw@localhost:6379/0",
                "user@x",
                id="redis",
            ),
            pytest.param(
                CustomDsn,
                "custom://user%40x:pw@host/path",
                "user@x",
                id="custom-base-dsn",
            ),
        ],
    )
    def test_username_is_decoded_across_dsn_types(
        self, dsn_type: type[BaseDsn], url: str, expected_username: str
    ) -> None:
        """Percent-escapes in the username decode once, on every DSN type."""
        dsn = dsn_type(url)

        assert dsn.username == expected_username

    def test_username_distinguishes_absent_from_explicitly_empty(self) -> None:
        """An absent username is None; an explicitly empty one is ""."""

        absent = PostgresDsn("postgresql://localhost:5432/db")
        empty = PostgresDsn("postgresql://:@localhost:5432/db")

        assert absent.username is None
        assert empty.username == ""

    def test_decoded_username_keeps_wire_level_representations(self) -> None:
        """Decoding affects only the property, not the parsed view or the URL."""
        url = "postgresql://user%40x:pw@localhost:5432/db"
        dsn = PostgresDsn(url)

        assert dsn.parsed.username == "user%40x"
        assert str(dsn) == url
        assert repr(dsn) == repr("postgresql://user%40x:***@localhost:5432/db")
