"""Secret-redaction regression tests.

Contract:
- ``repr(dsn)`` / ``repr(config)`` mask the password (safe display).
- ``str(dsn)`` / f-strings stay RAW so the DSN is usable as a connection
  string (drivers read the object's buffer). Masking ``str`` broke that idiom.
- Exception messages and ``describe()`` / ``generate_env_example()`` mask,
  including ``Optional[DSN]`` fields.
- A ``SecretStr`` constraint error carries no plaintext anywhere in its
  exception chain (``__cause__`` / ``__context__``).
- ``redact_url_password`` masks userinfo, port-position, AND sensitive
  query-string keys.

Known, documented limitation: because DSN types subclass ``str``, raw buffer
operations (``.encode()``, ``json.dumps``, concatenation) still expose the
value. Use ``SecretStr`` for values that must never appear in serialized output.
"""

import json
import logging
import traceback
from enum import Enum
from typing import Any

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    MultipleValidationErrors,
    TypeCoercionError,
)
from dotenvmodel._redaction import redact_url_password
from dotenvmodel.types import BaseDsn, PostgresDsn, RedisDsn, SecretStr
from tests.conftest import assert_secret_absent_from_chain

SECRET = "s3cr3t-pw"
DSN = f"postgresql://dbuser:{SECRET}@db.example.com:5432/appdb"
MULTI_HOST_DSN = (
    f"postgresql://dbuser:{SECRET}@primary.db.internal:5432,"
    "replica.db.internal:5432/appdb?target_session_attrs=read-write"
)


class _DsnConfig(DotEnvConfig):
    database_url: PostgresDsn = Field()


def _config() -> _DsnConfig:
    return _DsnConfig.load_from_dict({"DATABASE_URL": DSN})


def _single_field_config(field_type: Any, **field_kwargs: Any) -> type[DotEnvConfig]:
    """Build a config class with one ``payload`` field of ``field_type``."""
    namespace: dict[str, Any] = {
        "__annotations__": {"payload": field_type},
        "payload": Field(**field_kwargs),
    }
    return type("Config", (DotEnvConfig,), namespace)


class TestDsnDisplayRedaction:
    """repr()-family paths mask the password; str() stays usable."""

    def test_repr_of_dsn_masks_password(self) -> None:
        assert SECRET not in repr(_config().database_url)

    def test_repr_of_config_masks_dsn_password(self) -> None:
        assert SECRET not in repr(_config())

    def test_repr_style_logging_masks_password(self, caplog) -> None:
        config = _config()
        with caplog.at_level(logging.INFO):
            logging.getLogger("test").info("connecting to %r", config.database_url)
        assert SECRET not in caplog.text

    def test_masked_repr_keeps_useful_structure(self) -> None:
        shown = repr(_config().database_url)
        assert "db.example.com" in shown
        assert "postgresql" in shown
        assert "dbuser" in shown


class TestDsnStillUsable:
    """The DSN must remain usable as a real connection string."""

    def test_str_returns_the_raw_connection_string(self) -> None:
        # str(dsn) is the raw value so the
        # create_engine(str(url)) / redis.from_url(str(url)) idiom keeps working.
        assert str(_config().database_url) == DSN

    def test_fstring_returns_raw_value(self) -> None:
        assert str(SECRET) in f"{_config().database_url}"

    def test_equality_and_accessors_intact(self) -> None:
        d = _config().database_url
        assert d == DSN
        assert d.password == SECRET
        assert d.host == "db.example.com"
        assert d.port == 5432

    def test_passwordless_dsn_roundtrips(self) -> None:
        class Config(DotEnvConfig):
            redis_url: RedisDsn = Field()

        config = Config.load_from_dict({"REDIS_URL": "redis://localhost:6379/0"})
        assert str(config.redis_url) == "redis://localhost:6379/0"
        assert repr(config.redis_url) == repr("redis://localhost:6379/0")


class TestDsnCoercionErrorRedaction:
    """A DSN that fails coercion must not echo its password in the error."""

    def _assert_password_masked(self, error: TypeCoercionError) -> None:
        assert_secret_absent_from_chain(error, SECRET)

    def test_type_coercion_error_masks_password(self) -> None:
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        bad = f"ftp://dbuser:{SECRET}@db.example.com/appdb"
        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": bad})
        assert SECRET not in str(exc_info.value)

    @pytest.mark.parametrize(
        "bad",
        [
            f"postgresql://user:{SECRET}@[::1:5432/db",
            f"postgresql://user:{SECRET}\N{FULLWIDTH COLON}@db.example.com/appdb",
        ],
        ids=["invalid-ipv6", "invalid-netloc-characters"],
    )
    def test_malformed_url_does_not_leak_password_in_exception(self, bad: str) -> None:
        # urlparse() raises for both inputs; its NFKC error quotes the netloc.
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": bad})

        error = exc_info.value
        assert SECRET not in str(error)
        assert SECRET not in error.error_msg
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_aggregated_dsn_errors_keep_passwords_masked(self) -> None:
        """Error aggregation must not reintroduce raw DSN values or exception chains."""

        class Config(DotEnvConfig):
            primary_url: PostgresDsn = Field()
            replica_url: PostgresDsn = Field()

        bad = f"postgresql://dbuser:{SECRET}/appdb"
        with pytest.raises(MultipleValidationErrors) as exc_info:
            Config.load_from_dict({"PRIMARY_URL": bad, "REPLICA_URL": bad})

        assert SECRET not in str(exc_info.value)
        assert len(exc_info.value.errors) == 2
        for error in exc_info.value.errors:
            assert SECRET not in repr(error.value)
            assert error.__cause__ is None
            assert error.__context__ is None

    def test_port_position_password_never_reaches_the_error(self) -> None:
        # No "@host": urlparse reads the netloc tail as the port, and
        # CPython's ValueError quotes the password text in its message.
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        bad = f"postgresql://dbuser:{SECRET}/appdb"
        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": bad})

        err = exc_info.value
        assert "invalid port" in err.error_msg
        assert err.__cause__ is None
        assert err.__context__ is None
        self._assert_password_masked(err)

    def test_nested_dsn_list_errors_keep_passwords_masked(self) -> None:
        """Outer collection errors must not reattach a masked child's raw input."""

        class Config(DotEnvConfig):
            database_urls: list[list[PostgresDsn]] = Field()

        bad = f"postgresql://dbuser:{SECRET}/appdb"
        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URLS": bad})

        self._assert_password_masked(exc_info.value)

    @pytest.mark.parametrize(
        "bad",
        [
            f"primary=postgresql://dbuser:{SECRET}/appdb",
            f"postgresql://dbuser:{SECRET}/appdb",
        ],
        ids=["invalid-dsn-value", "missing-pair-separator"],
    )
    def test_dsn_dict_errors_keep_passwords_masked(self, bad: str) -> None:
        """Sensitive dict failures mask both coercion and malformed-pair errors."""

        class Config(DotEnvConfig):
            databases: dict[str, PostgresDsn] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASES": bad})

        self._assert_password_masked(exc_info.value)

    @pytest.mark.parametrize("optional", [False, True], ids=["non-optional", "optional"])
    def test_union_dsn_coercion_error_masks_password(self, optional: bool) -> None:
        """Unsupported multi-member DSN unions must not echo port-position secrets."""
        if optional:

            class Config(DotEnvConfig):
                dsn: PostgresDsn | RedisDsn | None = Field()

            config_cls: type[DotEnvConfig] = Config
        else:

            class NonOptionalConfig(DotEnvConfig):
                dsn: PostgresDsn | RedisDsn = Field()

            config_cls = NonOptionalConfig

        bad = f"postgresql://dbuser:{SECRET}/appdb"
        with pytest.raises(TypeCoercionError) as exc_info:
            config_cls.load_from_dict({"DSN": bad})

        err = exc_info.value
        assert err.__cause__ is None
        assert err.__context__ is None
        self._assert_password_masked(err)

    def test_unsupported_sensitive_generic_masks_secret(self) -> None:
        """Unsupported generics holding SecretStr or BaseDsn mask raw input."""

        class Config(DotEnvConfig):
            tokens: frozenset[SecretStr] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"TOKENS": f"tok1,{SECRET}"})

        err = exc_info.value
        assert "Unsupported generic type" in err.error_msg
        assert err.__cause__ is None
        assert err.__context__ is None
        self._assert_password_masked(err)

    def test_unsupported_sensitive_str_subclass_masks_secret(self) -> None:
        """An unsupported SecretStr subclass still masks its raw input on coercion error."""

        class CustomSecret(SecretStr):
            pass

        class Config(DotEnvConfig):
            token: CustomSecret = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"TOKEN": SECRET})

        err = exc_info.value
        assert "Unsupported type" in err.error_msg
        assert err.__cause__ is None
        assert err.__context__ is None
        self._assert_password_masked(err)

    def test_custom_dsn_subclass_error_never_echoes_its_prose(self) -> None:
        """A custom DSN's diagnostic is generic, so its own exception prose cannot leak."""

        class LeakyDsn(BaseDsn):
            allowed_schemes = ("custom",)

            @classmethod
            def _parse_url(cls, value: str) -> Any:
                raise ValueError(f"cannot parse {value}")

        class Config(DotEnvConfig):
            endpoint: LeakyDsn = Field()

        bad = f"custom://dbuser:{SECRET}@db.example.com/appdb"
        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"ENDPOINT": bad})

        err = exc_info.value
        assert err.error_msg == "Invalid LeakyDsn value"
        assert err.value == SecretStr("**********")
        assert err.__cause__ is None
        assert err.__context__ is None
        self._assert_password_masked(err)

    def test_custom_dsn_type_error_is_never_echoed_through_its_prose(self) -> None:
        """A subclass hook that rejects with TypeError is masked like a ValueError."""

        class RaisingDsn(BaseDsn):
            allowed_schemes = ("custom",)

            @classmethod
            def _parse_url(cls, value: str) -> Any:
                raise TypeError(f"cannot parse {value}")

        class Config(DotEnvConfig):
            endpoint: RaisingDsn = Field()

        bad = f"custom://dbuser:{SECRET}@db.example.com/appdb"
        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"ENDPOINT": bad})

        err = exc_info.value
        assert err.error_msg == "Invalid RaisingDsn value"
        assert err.value == SecretStr("**********")
        assert err.__cause__ is None
        assert err.__context__ is None
        self._assert_password_masked(err)

    def test_declarative_dsn_error_keeps_scheme_diagnostic_without_caller_context(self) -> None:
        """A declarative subclass keeps the scheme diagnostic and drops the caller's context."""

        class CustomDsn(BaseDsn):
            allowed_schemes = ("custom",)

        class Config(DotEnvConfig):
            endpoint: CustomDsn = Field()

        try:
            raise ValueError(SECRET)
        except ValueError:
            with pytest.raises(TypeCoercionError) as exc_info:
                Config.load_from_dict({"ENDPOINT": "https://db.example.com/appdb"})

        err = exc_info.value
        assert err.error_msg == "URL scheme must be custom, got: https"
        assert err.__cause__ is None
        assert err.__context__ is None
        self._assert_password_masked(err)

    def test_hook_overriding_dsn_error_is_generic_and_drops_caller_context(self) -> None:
        """An overridden hook is arbitrary code, so its message is never surfaced."""

        class CustomDsn(BaseDsn):
            allowed_schemes = ("custom",)

            @classmethod
            def _parse_url(cls, value: str) -> Any:
                raise ValueError(f"rejected {value}")

        class Config(DotEnvConfig):
            endpoint: CustomDsn = Field()

        try:
            raise ValueError(SECRET)
        except ValueError:
            with pytest.raises(TypeCoercionError) as exc_info:
                Config.load_from_dict(
                    {"ENDPOINT": f"custom://dbuser:{SECRET}@db.example.com/appdb"}
                )

        err = exc_info.value
        assert err.error_msg == "Invalid CustomDsn value"
        assert err.__cause__ is None
        assert err.__context__ is None
        self._assert_password_masked(err)

    def test_nested_custom_dsn_error_drops_preexisting_exception_context(self) -> None:
        """Collection wrapping must not reattach the caller's exception around a safe child."""

        class CustomDsn(BaseDsn):
            allowed_schemes = ("custom",)

        class Config(DotEnvConfig):
            endpoints: list[CustomDsn] = Field()

        try:
            raise ValueError(SECRET)
        except ValueError:
            with pytest.raises(TypeCoercionError) as exc_info:
                Config.load_from_dict({"ENDPOINTS": "https://db.example.com/appdb"})

        self._assert_password_masked(exc_info.value)

    def test_aggregated_nested_custom_dsn_errors_drop_preexisting_context(self) -> None:
        """Aggregation must recognise a detached diagnostic below collection wrappers."""

        class CustomDsn(BaseDsn):
            allowed_schemes = ("custom",)

        class Config(DotEnvConfig):
            primary: list[CustomDsn] = Field()
            replica: list[CustomDsn] = Field()

        try:
            raise ValueError(SECRET)
        except ValueError:
            with pytest.raises(MultipleValidationErrors) as exc_info:
                Config.load_from_dict(
                    {
                        "PRIMARY": "https://primary.example.com/appdb",
                        "REPLICA": "https://replica.example.com/appdb",
                    }
                )

        assert_secret_absent_from_chain(exc_info.value, SECRET)
        for error in exc_info.value.errors:
            assert_secret_absent_from_chain(error, SECRET)

    @pytest.mark.parametrize(
        ("bad", "expected_message"),
        [
            (
                f"postgres+asyncpg://dbuser:{SECRET}@db.example.com/appdb",
                "URL scheme must be postgresql or postgres",
            ),
            (
                f"postgresql+asyncpg:/dbuser:{SECRET}@db.example.com/appdb"
                "?host=/var/run/postgresql",
                "URL is malformed",
            ),
            (
                f"postgresql+asyncpg://dbuser:{SECRET}@[::1:5432/appdb",
                "URL is malformed",
            ),
        ],
        ids=["invalid-driver-base", "missing-authority-slash", "malformed-ipv6"],
    )
    def test_invalid_driver_dsn_coercion_masks_password(
        self, bad: str, expected_message: str
    ) -> None:
        """Rejected driver DSNs keep credentials out of the real config error surface."""

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": bad})

        err = exc_info.value
        assert expected_message in err.error_msg
        assert err.value == SecretStr("**********")
        assert err.__cause__ is None
        assert err.__context__ is None
        self._assert_password_masked(err)

    def test_enum_with_dsn_members_masks_passwords_on_coercion_error(self) -> None:
        """Enum coercion errors mask both DSN member passwords and sensitive input."""
        member_secret = "m3mb3r-pw"

        class DbEndpoint(Enum):
            PRIMARY = PostgresDsn(f"postgresql://dbuser:{member_secret}@db.example.com/appdb")

        class Config(DotEnvConfig):
            endpoint: DbEndpoint = Field()

        bad = f"postgresql://dbuser:{SECRET}/appdb"
        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"ENDPOINT": bad})

        err = exc_info.value
        assert member_secret not in str(err)
        assert member_secret not in err.error_msg
        self._assert_password_masked(err)


class TestDsnDefaultRedactionInDocs:
    """describe()/generate_env_example() must not print DSN default creds."""

    def _cls(self, annotation: str = "plain") -> type[DotEnvConfig]:
        if annotation == "optional":

            class OptionalDsnConfig(DotEnvConfig):
                database_url: PostgresDsn | None = Field(default=DSN)

            return OptionalDsnConfig

        class PlainDsnConfig(DotEnvConfig):
            database_url: PostgresDsn = Field(default=DSN)

        return PlainDsnConfig

    def test_describe_table_masks_default(self) -> None:
        assert SECRET not in self._cls().describe(output_format="table")

    def test_describe_markdown_masks_default(self) -> None:
        assert SECRET not in self._cls().describe(output_format="markdown")

    def test_describe_html_masks_default(self) -> None:
        assert SECRET not in self._cls().describe(output_format="html")

    def test_env_example_masks_default(self) -> None:
        assert SECRET not in self._cls().generate_env_example()

    def test_optional_dsn_default_masked_in_env_example(self) -> None:
        # Union/Optional field_type is not a BaseDsn subclass; must still mask.
        assert SECRET not in self._cls("optional").generate_env_example()

    def test_optional_dsn_default_masked_in_describe(self) -> None:
        assert SECRET not in self._cls("optional").describe(output_format="markdown")

    def test_multi_member_union_dsn_default_masked(self) -> None:
        # A DSN default in a multi-member union must still be masked.
        class Config(DotEnvConfig):
            database_url: PostgresDsn | RedisDsn | None = Field(default=DSN)

        assert SECRET not in Config.generate_env_example()
        assert SECRET not in Config.describe(output_format="markdown")

    def test_one_slash_scheme_typo_default_masked_in_describe_and_env_example(self) -> None:
        typo_dsn = f"postgresql:/dbuser:{SECRET}@host/db"

        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field(default=typo_dsn)

        env_example = Config.generate_env_example()
        described_table = Config.describe(output_format="table", truncate=False)
        described_markdown = Config.describe(output_format="markdown", truncate=False)

        assert SECRET not in env_example
        assert "postgresql:/dbuser:***@host/db" in env_example
        assert SECRET not in described_table
        assert "postgresql:/dbuser:***@host/db" in described_table
        assert SECRET not in described_markdown

    @pytest.mark.parametrize("annotation", [str, object], ids=["str", "object"])
    def test_value_typed_dsn_default_redacted_across_outputs(self, annotation: type) -> None:
        dsn_default = PostgresDsn(DSN)
        redacted = "postgresql://dbuser:***@db.example.com:5432/appdb"

        if annotation is str:

            class StrConfig(DotEnvConfig):
                endpoint: str = Field(default=dsn_default)

            config_cls: type[DotEnvConfig] = StrConfig
        else:

            class ObjectConfig(DotEnvConfig):
                endpoint: object = Field(default=dsn_default)

            config_cls = ObjectConfig

        table = config_cls.describe(output_format="table", truncate=False)
        described_json = config_cls.describe(output_format="json")
        env_example = config_cls.generate_env_example()

        for output in (table, described_json, env_example):
            assert SECRET not in output
            assert redacted in output

        payload = json.loads(described_json)
        assert payload["fields"][0]["default"] == f'"{redacted}"'

    def test_value_typed_secretstr_default_masked_across_outputs(self) -> None:
        class Config(DotEnvConfig):
            token: object = Field(default=SecretStr(SECRET))

        table = Config.describe(output_format="table", truncate=False)
        described_json = Config.describe(output_format="json")
        env_example = Config.generate_env_example()

        for output in (table, described_json, env_example):
            assert SECRET not in output
            assert "SecretStr(" not in output
            assert "**********" not in output

        assert "<secret>" in table
        assert json.loads(described_json)["fields"][0]["default"] == "<secret>"
        assert "# TOKEN=your_secret_here" in env_example

    def test_value_typed_empty_secretstr_default_renders_empty_across_outputs(self) -> None:
        class Config(DotEnvConfig):
            token: object = Field(default=SecretStr(""))

        table = Config.describe(output_format="table", truncate=False)
        described_json = Config.describe(output_format="json")
        env_example = Config.generate_env_example()

        assert '""' in table
        assert json.loads(described_json)["fields"][0]["default"] == '""'
        assert '# TOKEN=""' in env_example
        assert "SecretStr(" not in table
        assert "SecretStr(" not in described_json
        assert "SecretStr(" not in env_example


class TestMultiHostDsnRedaction:
    """libpq multi-host DSNs redact credentials on every display path."""

    def _loaded(self, url: str) -> PostgresDsn:
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        return Config.load_from_dict({"DATABASE_URL": url}).database_url

    def _described_default(self, url: str) -> tuple[str, str]:
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field(default=url)

        return (
            Config.describe(output_format="markdown", truncate=False),
            Config.generate_env_example(),
        )

    def test_repr_masks_password_and_keeps_every_host(self) -> None:
        shown = repr(self._loaded(MULTI_HOST_DSN))

        assert SECRET not in shown
        assert "primary.db.internal" in shown
        assert "replica.db.internal" in shown

    def test_describe_and_env_example_mask_default(self) -> None:
        described, env_example = self._described_default(MULTI_HOST_DSN)

        assert SECRET not in described
        assert SECRET not in env_example
        assert "replica" in described
        assert "replica.db.internal" in env_example

    def test_str_stays_the_raw_connection_string(self) -> None:
        assert str(self._loaded(MULTI_HOST_DSN)) == MULTI_HOST_DSN

    @pytest.mark.parametrize(
        ("url", "secrets"),
        [
            ("postgresql://dbuser:my pass@[::1],[2001:db8::1]/appdb", ("my pass",)),
            ("postgresql://dbuser:p@ss@[::1],[2001:db8::1]/appdb", ("p@ss",)),
            (
                f"postgresql://dbuser:{SECRET}@[::1],[2001:db8::1]/appdb?sslpassword=query-secret",
                (SECRET, "query-secret"),
            ),
        ],
        ids=["password-with-space", "password-with-at-sign", "sslpassword-query"],
    )
    def test_ipv6_secrets_never_displayed(self, url: str, secrets: tuple[str, ...]) -> None:
        """Unparseable multi-host IPv6 DSNs redact on repr and dotenv output."""
        loaded = self._loaded(url)
        described, env_example = self._described_default(url)

        for secret in secrets:
            assert secret not in repr(loaded)
            assert secret not in env_example
            assert secret not in described

    @pytest.mark.parametrize(
        "bad",
        [
            f"postgresql://dbuser:{SECRET}@h1.app:5432,[not-ipv6]:5433/appdb",
            f"postgresql://dbuser:{SECRET},other/appdb",
            f"postgresql://dbuser:{SECRET}@h1.app:5432,h2.app:notaport/appdb",
        ],
        ids=["malformed-bracket", "port-position-with-comma", "invalid-port"],
    )
    def test_malformed_multi_host_coercion_error_is_sanitized(self, bad: str) -> None:
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": bad})

        error = exc_info.value
        assert SECRET not in str(error)
        assert SECRET not in repr(error.value)
        assert error.__cause__ is None
        assert error.__context__ is None


class TestEmptyAuthorityDsnRedaction:
    """Empty-authority Unix socket DSNs redact with their structure intact."""

    CASES = (
        (
            "postgresql:///taskq?host=/var/run/postgresql&password=secret",
            "postgresql:///taskq?host=/var/run/postgresql&password=***",
        ),
        (
            "postgresql://?host=/var/run/postgresql&password=secret",
            "postgresql://?host=/var/run/postgresql&password=***",
        ),
        (
            "postgresql://taskq:secret@/taskq?host=/var/run/postgresql",
            "postgresql://taskq:***@/taskq?host=/var/run/postgresql",
        ),
        (
            "postgresql://user:p@ss@/db?host=/var/run/postgresql",
            "postgresql://user:***@/db?host=/var/run/postgresql",
        ),
        (
            "postgresql+asyncpg:///taskq?host=/var/run/postgresql&password=secret",
            "postgresql+asyncpg:///taskq?host=/var/run/postgresql&password=***",
        ),
    )

    @pytest.mark.parametrize(
        ("url", "masked"),
        CASES,
        ids=[
            "three-slash",
            "empty-authority",
            "userinfo",
            "at-sign-password",
            "driver-scheme",
        ],
    )
    def test_loaded_dsn_masks_password_and_keeps_structure(self, url: str, masked: str) -> None:
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        config = Config.load_from_dict({"DATABASE_URL": url})

        assert str(config.database_url) == url  # raw value stays usable
        assert masked in repr(config.database_url)
        assert masked in repr(config)

    @pytest.mark.parametrize(
        ("url", "masked"),
        CASES,
        ids=[
            "three-slash",
            "empty-authority",
            "userinfo",
            "at-sign-password",
            "driver-scheme",
        ],
    )
    def test_default_dsn_masked_in_describe_and_env_example(self, url: str, masked: str) -> None:
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field(default=url)

        env_example = Config.generate_env_example()
        described_table = Config.describe(output_format="table", truncate=False)
        described_markdown = Config.describe(output_format="markdown", truncate=False)

        assert url not in env_example
        assert masked in env_example
        assert url not in described_table
        assert masked in described_table
        assert url not in described_markdown
        assert f'`"{masked}"`' in described_markdown

    @pytest.mark.parametrize(
        "bad",
        [
            f"postgresql:///mydb?password={SECRET}",
            f"postgresql://?host=&password={SECRET}",
            f"postgresql://dbuser:{SECRET}/db?host=/var/run/postgresql",
        ],
        ids=["hostless-empty-authority", "empty-host-param", "forgotten-at-sign"],
    )
    def test_invalid_empty_authority_dsn_error_leaks_nothing(self, bad: str) -> None:
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": bad})

        error = exc_info.value
        assert SECRET not in str(error)
        assert SECRET not in error.error_msg
        assert error.value == SecretStr("**********")
        assert error.__cause__ is None
        assert error.__context__ is None


class TestRedactionHelper:
    """The standalone helper masks userinfo and sensitive query keys."""

    def test_userinfo_password_masked(self) -> None:
        assert redact_url_password(DSN) == "postgresql://dbuser:***@db.example.com:5432/appdb"

    @pytest.mark.parametrize(
        "url",
        [
            "postgresql://user:@db.example.com:5432/appdb",
            "postgresql://:@db.example.com:5432/appdb",
        ],
    )
    def test_explicit_empty_userinfo_password_not_masked(self, url: str) -> None:
        # ``user:@host`` / ``:@host`` carry no secret to mask; no ``***`` is
        # fabricated for the empty password component.
        assert redact_url_password(url) == url

    def test_query_string_password_masked(self) -> None:
        out = redact_url_password("redis://localhost:6379/0?password=s3cr3t&db=0")
        assert "s3cr3t" not in out
        assert "***" in out
        assert "db=0" in out

    def test_query_string_token_masked(self) -> None:
        out = redact_url_password("https://api.example.com/v1?api_key=abc123")
        assert "abc123" not in out
        assert "***" in out

    def test_sslpassword_query_masked(self) -> None:
        # libpq's sslpassword must be caught (substring match, not exact set).
        out = redact_url_password("postgresql://h/db?sslmode=require&sslpassword=secret")
        assert "secret" not in out
        assert "sslmode=require" in out

    def test_hyphenated_and_prefixed_secret_keys_masked(self) -> None:
        assert "abc" not in redact_url_password("https://h/p?x-api-key=abc")
        assert "abc" not in redact_url_password("https://h/p?db_password=abc")

    def test_benign_query_params_preserved_verbatim(self) -> None:
        # Masking a sensitive key must not re-encode unrelated params.
        out = redact_url_password("https://h/p?note=a%20b&password=x&tag=1&tag=2")
        assert "note=a%20b" in out  # not normalized to a+b
        assert "tag=1" in out and "tag=2" in out
        assert "password=***" in out  # value masked, key preserved

    def test_lookalike_key_not_masked(self) -> None:
        # 'author' contains 'auth' but is not a secret; must survive.
        out = redact_url_password("https://h/p?author=jane&mode=ssl")
        assert out == "https://h/p?author=jane&mode=ssl"

    def test_fragment_secret_masked(self) -> None:
        # OAuth implicit-flow style secret in the fragment.
        out = redact_url_password("https://api.example.com/cb#access_token=abc123&state=xyz")
        assert "abc123" not in out
        assert "***" in out
        assert "state=xyz" in out

    def test_ipv6_host_and_port_preserved(self) -> None:
        out = redact_url_password("postgresql://u:pw@[2001:db8::1]:5432/db")
        assert "pw" not in out.split("@")[0].split(":")[-1]
        assert "[2001:db8::1]:5432" in out

    def test_unparseable_url_returned_unchanged(self) -> None:
        assert redact_url_password("http://[::1") == "http://[::1"

    def test_non_url_string_returned_unchanged(self) -> None:
        assert redact_url_password("just-a-plain-value") == "just-a-plain-value"

    def test_unparseable_non_anchored_url_still_masks_userinfo(self) -> None:
        # The malformed scheme-less authority takes the non-anchored fallback;
        # its query contains an embedded URL whose password still needs masking.
        value = "//[::1?redirect=postgresql://user:pw@host/db"
        assert redact_url_password(value) == "//[::1?redirect=postgresql://user:***@host/db"

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (
                "postgresql://user:my pass@[::1],[2001:db8::1]/db",
                "postgresql://user:***@[::1],[2001:db8::1]/db",
            ),
            (
                " postgresql://user:my pass@[::1],[2001:db8::1]/db",
                " postgresql://user:***@[::1],[2001:db8::1]/db",
            ),
            (
                "postgresql://user:pa:ss@[::1],[2001:db8::1]/db",
                "postgresql://user:***@[::1],[2001:db8::1]/db",
            ),
            (
                "postgresql://user:pa;ss@[::1],[2001:db8::1]/db",
                "postgresql://user:***@[::1],[2001:db8::1]/db",
            ),
            (
                "postgresql://u:p@ss@[::1],[2001:db8::1]/db",
                "postgresql://u:***@[::1],[2001:db8::1]/db",
            ),
            (
                "postgresql://user:my\npass@[::1],[2001:db8::1]/db",
                "postgresql://user:***@[::1],[2001:db8::1]/db",
            ),
        ],
        ids=["space", "leading-space", "colon", "semicolon", "at-sign", "newline"],
    )
    def test_unparseable_multi_host_password_masked_whole(self, url: str, expected: str) -> None:
        # urlparse() rejects the multi-bracket netloc, so the anchored fallback
        # must mask the whole userinfo password, not stop at whitespace.
        assert redact_url_password(url) == expected

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (
                "postgresql://user:my pass@[::1],[2001:db8::1]/db?password=s3cr3t&sslmode=require",
                "postgresql://user:***@[::1],[2001:db8::1]/db?password=***&sslmode=require",
            ),
            (
                "postgresql://user:my pass@[::1],[2001:db8::1]/db#access_token=tok3n&state=x",
                "postgresql://user:***@[::1],[2001:db8::1]/db#access_token=***&state=x",
            ),
            (
                "postgresql://user:my pass@[::1],[2001:db8::1]/db;password=s3cr3t?q=1",
                "postgresql://user:***@[::1],[2001:db8::1]/db;password=***?q=1",
            ),
        ],
        ids=["query", "fragment", "semicolon-params"],
    )
    def test_unparseable_multi_host_url_still_masks_sensitive_parts(
        self, url: str, expected: str
    ) -> None:
        assert redact_url_password(url) == expected

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("postgresql://dbuser:secret/db", "postgresql://dbuser:***/db"),
            ("postgresql://dbuser:pa:ss/db", "postgresql://dbuser:***/db"),
            ("postgresql://dbuser:pa:123/db", "postgresql://dbuser:***/db"),
            ("postgresql://dbuser:12\n34/db", "postgresql://dbuser:***/db"),
            ("//dbuser:12\n34/db", "//dbuser:***/db"),
            (" //dbuser:12\n34/db", "//dbuser:***/db"),
            ("postgresql://dbuser:secret,other/db", "postgresql://dbuser:***/db"),
            ("postgresql://dbuser:my,secret/db", "postgresql://dbuser:***/db"),
            ("postgresql://h1:5432,dbuser:secret/db", "postgresql://h1:5432,dbuser:***/db"),
            (
                "postgresql://dbuser@db.example.com:secret/db",
                "postgresql://dbuser@db.example.com:***/db",
            ),
            ("postgresql://dbuser:65536/db", "postgresql://dbuser:***/db"),
            ("postgresql://[::1]junk:secret/db", "postgresql://[::1]junk:***/db"),
            (
                "postgresql://[::1],[2001:db8::1],dbuser:secret/db",
                "postgresql://[::1],[2001:db8::1],dbuser:***/db",
            ),
        ],
        ids=[
            "single-segment-password",
            "password-with-literal-colon",
            "password-with-colon-and-numeric-tail",
            "numeric-password-with-newline",
            "network-path-numeric-password-with-newline",
            "leading-space-network-path-numeric-password-with-newline",
            "password-then-comma-tail",
            "password-with-literal-comma",
            "valid-entry-before-password",
            "userinfo-and-port-position-password",
            "port-above-range",
            "malformed-bracket-suffix",
            "unparseable-multi-host-password",
        ],
    )
    def test_port_position_credential_masked(self, url: str, expected: str) -> None:
        # A forgotten '@host' leaves the password where the port belongs; neither
        # the single-segment nor the comma-containing forms may leak it, and a
        # present username must not hide a stray password in the port slot.
        assert redact_url_password(url) == expected

    @pytest.mark.parametrize(
        "url",
        [
            "postgresql://db.example.com/db",
            "postgresql://h1:5432,h2:5433/db",
            "postgresql://h1:0,h2:65535/db",
            "postgresql://h:0000005432/db",
            "postgresql://[::1]:5432,[2001:db8::1]:5433/db",
            "postgresql://[::1],[2001:db8::1]/db",
        ],
        ids=[
            "single-host-no-port",
            "multi-host-ports",
            "port-range-bounds",
            "leading-zero-port",
            "multi-host-ipv6-ports",
            "multi-host-ipv6-no-ports",
        ],
    )
    def test_credential_free_host_list_preserved(self, url: str) -> None:
        assert redact_url_password(url) == url

    def test_long_port_position_secret_masked_without_error(self) -> None:
        # A pasted opaque token can be thousands of digits; the port check must
        # not hand it to int() (which rejects >4300 digit strings).
        assert (
            redact_url_password(f"postgresql://dbuser:{'9' * 5000}/db")
            == "postgresql://dbuser:***/db"
        )

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("postgresql:/dbuser:S3CR3T@host/db", "postgresql:/dbuser:***@host/db"),
            ("postgresql:/dbuser:my p@ss@host/db", "postgresql:/dbuser:***@host/db"),
            ("postgresql:/user:secret@host/db", "postgresql:/user:***@host/db"),
            (
                "postgresql:/dbuser:S3CR3T@[::1],[2001:db8::1]/db",
                "postgresql:/dbuser:***@[::1],[2001:db8::1]/db",
            ),
            (
                "postgresql:/dbuser:S3CR3T@host/db?password=qsec&sslmode=require",
                "postgresql:/dbuser:***@host/db?password=***&sslmode=require",
            ),
            (
                "postgresql+asyncpg:/dbuser:S3CR3T@host/db",
                "postgresql+asyncpg:/dbuser:***@host/db",
            ),
        ],
        ids=[
            "basic",
            "whitespace-and-at-in-password",
            "userinfo-no-extra-slash",
            "multi-host-ipv6",
            "with-query-secret",
            "driver-scheme",
        ],
    )
    def test_one_slash_scheme_typo_masks_userinfo(self, url: str, expected: str) -> None:
        # A missing second slash moves userinfo into urlparse().path; masking
        # must still redact the password without losing query redaction.
        assert redact_url_password(url) == expected

    @pytest.mark.parametrize(
        "url",
        [
            "file:/dir:v1/foo",
            "postgresql:///mydb",
            "postgresql:/path/u:p@h",
            "postgresql:/user@host/db",
            "postgresql:/user:@host/db",
        ],
        ids=[
            "benign-colon-path",
            "three-slash-empty-authority",
            "deeper-path-segment",
            "username-without-password",
            "empty-password",
        ],
    )
    def test_one_slash_non_userinfo_paths_preserved(self, url: str) -> None:
        assert redact_url_password(url) == url

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (
                "postgresql:///taskq?host=/var/run/postgresql&password=secret",
                "postgresql:///taskq?host=/var/run/postgresql&password=***",
            ),
            (
                "postgresql://?host=/var/run/postgresql&password=secret",
                "postgresql://?host=/var/run/postgresql&password=***",
            ),
            (
                "postgresql://taskq:secret@/taskq?host=/var/run/postgresql",
                "postgresql://taskq:***@/taskq?host=/var/run/postgresql",
            ),
            (
                "postgresql://user:p@ss@/db?host=/var/run/postgresql",
                "postgresql://user:***@/db?host=/var/run/postgresql",
            ),
            ("postgresql:///db#access_token=tok3n", "postgresql:///db#access_token=***"),
            ("postgresql:////db?password=secret", "postgresql:////db?password=***"),
            ("//?password=s3cr3t", "//?password=***"),
            ("http:///p?password=x", "http:///p?password=***"),
        ],
        ids=[
            "three-slash-query-password",
            "empty-authority-query-password",
            "userinfo-empty-authority",
            "at-sign-password-empty-authority",
            "fragment-secret",
            "double-slash-path-prefix",
            "network-path-query",
            "uses-netloc-empty-authority",
        ],
    )
    def test_empty_netloc_keeps_double_slash_while_masking(self, url: str, expected: str) -> None:
        # urllib.parse drops "//" when rebuilding an empty-netloc URI whose
        # scheme is not in uses_netloc; masking must not corrupt the structure.
        assert redact_url_password(url) == expected


class TestRedactionInternals:
    """Direct unit tests pinning the redaction helpers' contracts."""

    def test_is_sensitive_key_secret_words(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        for key in (
            "password",
            "pwd",
            "passphrase",
            "passcode",
            "secret",
            "token",
            "auth",
            "authorization",
            "api_key",
            "apikey",
            "credential",
            "signature",
            "sig",
            "jwt",
            "bearer",
            "sessionid",
            "hmac",
        ):
            assert _is_sensitive_key(key), key

    def test_is_sensitive_key_empty(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        assert not _is_sensitive_key("")
        assert not _is_sensitive_key("   ")
        assert not _is_sensitive_key("_")  # all-separator key -> no tokens
        assert not _is_sensitive_key("--")

    def test_is_sensitive_key_secret_compounds(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        for key in (
            "sslpassword",
            "sslpassphrase",
            "db_password",
            "x-api-key",
            "clientSecret",
            "access-token",
            "access_token",
            "refresh_token",
            "client_secret",
            "private_key",
            "access_key",
            "X-Amz-Signature",
        ):
            assert _is_sensitive_key(key), key

    def test_is_sensitive_key_benign(self) -> None:
        # Only exact-token lookalikes are benign; qualified `*_key`/`*_token`
        # compounds mask by design (no carve-outs — see module docstring).
        from dotenvmodel._redaction import _is_sensitive_key

        for key in (
            "author",
            "keyboard",
            "mode",
            "host",
            "note",
            "tag",
            "username",
            "tokenizer",
            "secretary",
            "monkey",
        ):
            assert not _is_sensitive_key(key), key

    def test_qualified_key_and_token_compounds_mask_by_design(self) -> None:
        # A benign carve-out list is itself a leak surface (each entry a
        # potential false negative), so any `*_key`/`*_token` masks.
        # Over-masking here is the cheap failure.
        from dotenvmodel._redaction import _is_sensitive_key

        for key in (
            "sort_key",
            "public_key",
            "partition_key",
            "foreign_key",
            "token_endpoint",
            "token_type",
        ):
            assert _is_sensitive_key(key), key

    def test_bare_query_key_without_value_preserved(self) -> None:
        # A flag-style key with no "=" must be left untouched.
        assert redact_url_password("https://h/p?flag&password=x") == "https://h/p?flag&password=***"

    def test_blank_sensitive_value_not_corrupted(self) -> None:
        # Nothing to mask (empty value); the URL must round-trip unchanged.
        assert redact_url_password("https://h/p?password=&db=1") == "https://h/p?password=&db=1"

    def test_no_sensitive_key_returns_input_unchanged(self) -> None:
        url = "https://h/p?mode=ssl&region=us-east-1"
        assert redact_url_password(url) == url

    def test_presigned_url_signature_masked(self) -> None:
        # The signature IS the credential in an AWS/Azure presigned URL.
        out = redact_url_password(
            "https://s3.example.com/o?X-Amz-Credential=AKIA&X-Amz-Signature=abcdef"
        )
        assert "abcdef" not in out
        assert "***" in out

    def test_lookalike_token_key_not_masked_but_compounds_are(self) -> None:
        # `tokenizer` is a lookalike (exact-token match keeps it benign);
        # `token_endpoint`/`sort_key` mask under the no-carve-out contract.
        out = redact_url_password(
            "https://h/v1?tokenizer=cl100k&token_endpoint=/oauth&sort_key=name"
        )
        assert "tokenizer=cl100k" in out
        assert "token_endpoint=***" in out
        assert "sort_key=***" in out

    def test_semicolon_is_data_not_a_separator(self) -> None:
        # Per the WHATWG URL standard (and Python 3.10+ parse_qsl), only '&'
        # separates params; a ';' stays inside its value. A secret value that
        # contains ';' is masked whole (no tail leak).
        out = redact_url_password("https://h/p?password=secret;db=0")
        assert "secret" not in out
        assert out == "https://h/p?password=***"

    def test_base64_value_with_equals_masked_whole(self) -> None:
        out = redact_url_password("https://h/cb?signature=Zm9vYmFy==")
        assert "Zm9vYmFy" not in out
        assert "***" in out

    def test_unparseable_url_still_masks_userinfo(self) -> None:
        # Even when urlparse raises, a userinfo password must be masked.
        out = redact_url_password("postgresql://user:s3cret@[::1:5432/db")
        assert "s3cret" not in out
        assert "***" in out
        driver_out = redact_url_password("postgresql+asyncpg://user:s3cret@[::1:5432/db")
        assert "s3cret" not in driver_out
        assert "***" in driver_out

    def test_unparseable_url_still_masks_query_secret(self) -> None:
        # Malformed URL (bad IPv6) that also carries a query secret must not
        # leak it (a one-character typo must not reintroduce it).
        out = redact_url_password("redis://[::1:6379?password=s3cret")
        assert "s3cret" not in out
        out2 = redact_url_password("postgresql://user:pw@[::1:5432/db?sslpassword=SECRET")
        assert "SECRET" not in out2 and "pw" not in out2.split("@")[0].split(":")[-1]
        # Fragment secret on a malformed URL must also be masked.
        out3 = redact_url_password("redis://[::1:6379#access_token=abc123")
        assert "abc123" not in out3

    def test_separated_session_id_masked(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        for key in ("sessionid", "session_id", "sessionId", "SESSION_ID"):
            assert _is_sensitive_key(key), key

    def test_glued_compound_secrets_masked(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        for key in (
            "secretkey",
            "accesskey",
            "privatekey",
            "accesstoken",
            "clientsecret",
            "refreshtoken",
        ):
            assert _is_sensitive_key(key), key
        assert "AKIA" not in redact_url_password("https://h/p?secretkey=AKIAEXAMPLE")

    def test_identifier_key_compounds_mask_by_design(self) -> None:
        # Storage/pagination identifiers mask too — the benign-qualifier
        # lists were removed (each entry was a potential leak).
        from dotenvmodel._redaction import _is_sensitive_key

        for key in ("object_key", "index_key", "row_key", "continue_token", "start_token"):
            assert _is_sensitive_key(key), key

    def test_versioned_secret_keys_masked(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        for key in ("auth_token_v2", "access_key_v1", "refresh_token_v3", "api_key_2"):
            assert _is_sensitive_key(key), key
        # Versioned `*_key`/`*_token` compounds mask too (any-token rule);
        # a version suffix can no longer hide the secret word.
        for key in ("page_token_v2", "sort_key_v1", "api_key_v2beta"):
            assert _is_sensitive_key(key), key

    def test_ssl_key_masks_by_design(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        # ssl_key/sslkey usually holds a key-file *path*, but hiding a path in
        # an error message is cheap and a carve-out for it is a leak surface —
        # so it masks under the no-carve-out contract.
        assert _is_sensitive_key("ssl_key")
        assert _is_sensitive_key("sslkey")

    def test_at_sign_in_password_fully_masked_on_fallback(self) -> None:
        # Malformed URL whose password contains a literal '@' must not leak a tail.
        out = redact_url_password("postgresql://u:p@ss@[::1:5432/db")
        assert "p@ss" not in out
        assert "ss@" not in out

    def test_leading_userinfo_masked_even_with_later_scheme(self) -> None:
        # A scheme-less leading user:pw@host must mask even when '://' appears
        # later (e.g. in a redirect param) — the classic scheme-less userinfo leak.
        out = redact_url_password(
            "dbuser:s3cret@db.example.com/db?redirect=https://app.example.com"
        )
        assert "s3cret" not in out
        assert "dbuser" in out  # username preserved

    def test_email_shaped_value_not_masked(self) -> None:
        # word:word@host with no path/port is an email-ish value, not a DSN.
        for v in ("cc:john@example.com", "from:alice@example.com"):
            assert redact_url_password(v) == v

    def test_fallback_masks_semicolon_params(self) -> None:
        out = redact_url_password("https://[::1/path;password=s3cret?q=1")
        assert "s3cret" not in out
        assert "q=1" in out

    def test_fallback_masks_semicolon_params_without_path(self) -> None:
        out = redact_url_password("postgresql://user:pw@[::1:5432;sslpassword=s3cret")
        assert out == "postgresql://user:***@[::1:5432;sslpassword=***"

    def test_saml_pkce_session_and_plural_keys_masked(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        for key in (
            "SAMLResponse",
            "SAMLRequest",
            "code_verifier",
            "code_challenge",
            "jsessionid",
            "phpsessid",
            "sid",
            "session",
            "passwords",
            "secrets",
            "tokens",
            "keys",
            "secretaccesskey",
            "sharedaccesskey",
        ):
            assert _is_sensitive_key(key), key

    def test_password_value_with_semicolon_masked_whole(self) -> None:
        # A ';' inside a secret value must not leak the tail.
        out = redact_url_password("https://h/p?password=se;cret&db=0")
        assert "cret" not in out
        assert "db=0" in out

    def test_semicolon_in_benign_value_preserved(self) -> None:
        # ';' is data, not a separator: a benign value keeps it verbatim.
        out = redact_url_password("https://h/p?filter=a;b&password=x")
        assert "filter=a;b" in out
        assert "password=***" in out

    def test_more_secret_keys_masked(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        for key in (
            "totp",
            "client_assertion",
            "HMACKey",
            "storage_account_key",
            "Ocp-Apim-Subscription-Key",
            "pass",
            "access_token",
        ):
            assert _is_sensitive_key(key), key

    def test_lookalike_words_stay_benign_but_compounds_mask(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        # Exact-token matching keeps single-word lookalikes benign...
        assert not _is_sensitive_key("passwordless")
        # ...while qualified secret-word compounds all mask by design.
        for key in (
            "page_token",
            "next_token",
            "continuation_token",
            "signature_method",
            "auth_type",
            "token_endpoint",
            "authorization_endpoint",
        ):
            assert _is_sensitive_key(key), key


class TestUnionHelpers:
    """Direct unit tests for the describe() union-unwrapping helpers."""

    def test_union_members_plain_type(self) -> None:
        from dotenvmodel.describe.formatters import _union_members

        assert _union_members(int) == [int]

    def test_union_members_strips_none(self) -> None:
        from dotenvmodel.describe.formatters import _union_members

        assert _union_members(PostgresDsn | None) == [PostgresDsn]

    def test_is_type_in_union_multi_member(self) -> None:
        from dotenvmodel.describe.formatters import _is_type_in_union
        from dotenvmodel.types import BaseDsn

        assert _is_type_in_union(PostgresDsn | RedisDsn | None, BaseDsn)

    def test_is_type_in_union_absent(self) -> None:
        from dotenvmodel.describe.formatters import _is_type_in_union
        from dotenvmodel.types import BaseDsn

        assert not _is_type_in_union(int | str, BaseDsn)


class TestSecretStrExceptionChain:
    """SecretStr plaintext must not leak anywhere in the exception chain."""

    def _raise(self) -> ConstraintViolationError:
        secret_value = "super-secret-value-that-is-long"

        class Config(DotEnvConfig):
            token: SecretStr = Field(min_length=999)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TOKEN": secret_value})

        assert exc_info.value.constraint == "min_length=999"
        return exc_info.value

    def test_full_traceback_has_no_plaintext(self) -> None:
        exc = self._raise()
        rendered = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        assert "super-secret-value-that-is-long" not in rendered

    def test_no_plaintext_anywhere_in_chain(self) -> None:
        assert_secret_absent_from_chain(self._raise(), "super-secret-value-that-is-long")


class TestRejectBlankRedaction:
    """A blank-value rejection reports the mask, never the blank plaintext."""

    def test_secretstr_blank_error_masks_the_blank_plaintext(self) -> None:
        blank_plaintext = " " * 12

        class Config(DotEnvConfig):
            token: SecretStr = Field(strip=False, reject_blank=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TOKEN": blank_plaintext})

        error = exc_info.value
        assert error.constraint == "reject_blank=True"
        assert isinstance(error.value, SecretStr)
        assert repr(error.value) == "SecretStr('**********')"
        assert_secret_absent_from_chain(error, blank_plaintext)

    def test_a_sensitive_plain_str_blank_error_reports_the_mask(self) -> None:
        blank_plaintext = " " * 12

        class Config(DotEnvConfig):
            token: str = Field(sensitive=True, strip=False, reject_blank=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TOKEN": blank_plaintext})

        error = exc_info.value
        assert error.value == "**********"
        assert_secret_absent_from_chain(error, blank_plaintext)


class TestSecretChainAssertionHelper:
    """Positive controls proving the shared chain helper checks values, notes, aggregates, and links."""

    def test_detects_secret_in_str_of_value_when_repr_is_masked(self) -> None:
        class _MaskedReprLeakyStr:
            def __repr__(self) -> str:
                return "'**********'"

            def __str__(self) -> str:
                return SECRET

        error = TypeCoercionError("api_key", _MaskedReprLeakyStr(), "clean error")
        assert SECRET not in str(error)
        assert SECRET not in repr(error)
        assert SECRET not in repr(error.value)

        with pytest.raises(AssertionError):
            assert_secret_absent_from_chain(error, SECRET)

    def test_accepts_constraint_error_holding_masked_dsn_value(self) -> None:
        error = ConstraintViolationError(
            "database_url",
            PostgresDsn(DSN),
            "choices=['https://api.example.com']",
            "Value must be one of: ['https://api.example.com']",
        )
        assert SECRET not in str(error)
        assert SECRET not in repr(error.value)

        assert_secret_absent_from_chain(error, SECRET)

    def test_detects_secret_in_exception_notes(self) -> None:
        error = ValueError("clean error")
        error.add_note(f"note leaked {SECRET}")
        assert SECRET not in str(error)
        assert SECRET not in repr(error)

        with pytest.raises(AssertionError):
            assert_secret_absent_from_chain(error, SECRET)

    def test_detects_secret_in_multiple_validation_errors_child_cause(self) -> None:
        child = TypeCoercionError("api_key", "**********", "clean child error")
        child.__cause__ = ValueError(f"child cause leaked {SECRET}")
        aggregate = MultipleValidationErrors([child])
        assert SECRET not in str(aggregate)
        assert SECRET not in repr(aggregate)

        with pytest.raises(AssertionError):
            assert_secret_absent_from_chain(aggregate, SECRET)

    def test_detects_secret_in_exception_group_child_cause(self) -> None:
        child = ValueError("clean child")
        child.__cause__ = ValueError(f"group child cause leaked {SECRET}")
        group = ExceptionGroup("clean group", [child])
        assert SECRET not in str(group)
        assert SECRET not in repr(group)

        with pytest.raises(AssertionError):
            assert_secret_absent_from_chain(group, SECRET)

    def test_detects_secret_in_context_when_explicit_cause_is_clean(self) -> None:
        outer = ValueError("clean outer error")
        try:
            raise ValueError(f"context leaked {SECRET}")
        except ValueError:
            try:
                raise outer from ValueError("clean explicit cause")
            except ValueError as caught:
                err = caught

        assert err.__cause__ is not None
        assert err.__context__ is not None
        with pytest.raises(AssertionError):
            assert_secret_absent_from_chain(err, SECRET)

    def test_detects_secret_in_explicit_cause_when_context_is_clean(self) -> None:
        outer = ValueError("clean outer error")
        try:
            raise ValueError("clean ambient context")
        except ValueError:
            try:
                raise outer from ValueError(f"cause leaked {SECRET}")
            except ValueError as caught:
                err = caught

        assert err.__cause__ is not None
        assert err.__context__ is not None
        with pytest.raises(AssertionError):
            assert_secret_absent_from_chain(err, SECRET)


type _TokenAlias = SecretStr
type _DsnAlias = PostgresDsn


class TestSensitiveCollectionRedaction:
    """A collection of ``SecretStr``/DSN values masks wholesale.

    The collection is sensitive by declaration, so values are masked before any
    element is wrapped: an uncoerced default (plain ``str`` items) or a
    before-hook result must not reach a constraint error or ``repr(config)``.
    """

    @pytest.mark.parametrize(
        ("field_kwargs", "expected_constraint"),
        [
            pytest.param(
                {"default": ["tok-one", "tok-two"], "min_items": 3},
                "min_items=3",
                id="min_items",
            ),
            pytest.param(
                {"default": ["tok-one", "tok-two"], "max_items": 1},
                "max_items=1",
                id="max_items",
            ),
            pytest.param(
                {"default": ["tok-one"], "choices": [["other"]]},
                "choices=['<secret>']",
                id="choices",
            ),
        ],
    )
    def test_constraint_failure_on_unwrapped_default_masks_items(
        self, field_kwargs: dict[str, Any], expected_constraint: str
    ) -> None:
        config_cls = _single_field_config(list[SecretStr], **field_kwargs)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({})

        err = exc_info.value
        assert err.constraint == expected_constraint
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "tok-one")
        assert_secret_absent_from_chain(err, "tok-two")

    @pytest.mark.parametrize(
        ("field_type", "default"),
        [
            pytest.param(list[SecretStr], ["tok-one"], id="list"),
            pytest.param(dict[str, SecretStr], {"api": "tok-one"}, id="dict-value"),
            pytest.param(dict[SecretStr, str], {"tok-one": "v"}, id="dict-key"),
            pytest.param(set[SecretStr], {"tok-one"}, id="set"),
            pytest.param(tuple[SecretStr, ...], ("tok-one",), id="tuple"),
            pytest.param(list[list[SecretStr]], [["tok-one"]], id="nested-list"),
            pytest.param(list[SecretStr] | None, ["tok-one"], id="optional-list"),
        ],
    )
    def test_config_repr_masks_sensitive_collections_wholesale(
        self, field_type: Any, default: Any
    ) -> None:
        config_cls = _single_field_config(field_type, default=default)

        rendered = repr(config_cls.load_from_dict({}))

        assert "payload='**********'" in rendered
        assert "tok-one" not in rendered

    def test_config_repr_keeps_none_and_scalar_masks(self) -> None:
        """``None`` stays ``None``; scalar sensitive values keep their own repr."""

        class Config(DotEnvConfig):
            tokens: list[SecretStr] | None = Field(default=None)
            api_key: SecretStr = Field(default=SECRET)
            database_url: PostgresDsn = Field(default=DSN)

        rendered = repr(Config.load_from_dict({}))

        assert "tokens=None" in rendered
        assert "api_key=SecretStr('**********')" in rendered
        assert "database_url='postgresql://dbuser:***@db.example.com:5432/appdb'" in rendered
        assert SECRET not in rendered

    def test_type_alias_collection_coercion_error_redacts_secret(self) -> None:
        class Config(DotEnvConfig):
            tokens: list[_TokenAlias] = Field(default_factory=list)
            dsns: list[_DsnAlias] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"TOKENS": SECRET, "DSNS": f"not-a-dsn://{SECRET}"})

        assert_secret_absent_from_chain(exc_info.value, SECRET)
        assert exc_info.value.value == SecretStr("**********")

        # Valid aliased SecretStr collection loads and masks wholesale in repr.
        loaded = Config.load_from_dict({"TOKENS": SECRET, "DSNS": DSN})
        assert loaded.tokens == [SecretStr(SECRET)]
        assert SECRET not in repr(loaded)
        assert "tokens='**********'" in repr(loaded)

    @pytest.mark.parametrize(
        ("field_type", "raw"),
        [
            pytest.param("list[Cred]", SECRET, id="list"),
            pytest.param("dict[str, Cred]", f"primary={SECRET}", id="dict"),
            pytest.param("set[Cred]", SECRET, id="set"),
        ],
    )
    def test_collection_of_secret_enum_coercion_error_redacts_credential(
        self, field_type: str, raw: str
    ) -> None:
        from enum import Enum

        class Cred(Enum):
            PROD = SecretStr("sk-live-real-prod-token")

        namespace: dict[str, Any] = {
            "DotEnvConfig": DotEnvConfig,
            "Field": Field,
            "Cred": Cred,
        }
        exec(
            f"class Config(DotEnvConfig):\n    creds: {field_type} = Field()\n",
            namespace,
        )

        with pytest.raises(TypeCoercionError) as exc_info:
            namespace["Config"].load_from_dict({"CREDS": raw})

        assert_secret_absent_from_chain(exc_info.value, SECRET)
        assert SECRET not in repr(exc_info.value.value)

    def test_secret_enum_before_validator_error_redacts_credential(self) -> None:
        from enum import Enum

        from dotenvmodel import ValidatorContext, field_validator

        class Cred(Enum):
            PROD = SecretStr("sk-live-real-prod-token")

        class Config(DotEnvConfig):
            cred: Cred = Field()

            @field_validator("cred", mode="before")
            def reject_raw(self, value: str, ctx: ValidatorContext) -> str:
                raise ValueError(f"rejected raw credential {value}")

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"CRED": SECRET})

        assert_secret_absent_from_chain(exc_info.value, SECRET)
        assert SECRET not in repr(exc_info.value.value)


class TestCredentialLeakRegressions:
    """Leak paths that must stay masked on every display and error surface.

    The classifier masks on ANY secret-word token (not just the last), with no
    benign carve-out lists. Over-masking a ``sort_key`` in an error message
    costs nothing; under-masking a credential is a leak.
    """

    def test_schemeless_userinfo_password_masked(self) -> None:
        # The forgot-the-scheme typo: urlparse sees scheme="dbuser", no netloc.
        out = redact_url_password(f"dbuser:{SECRET}@db.example.com:5432/appdb")
        assert SECRET not in out
        assert "dbuser" in out
        assert "db.example.com:5432/appdb" in out

    def test_schemeless_dsn_not_leaked_in_coercion_error(self) -> None:
        # The same typo triggers the very error message that used to echo it.
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field()

        bad = f"dbuser:{SECRET}@db.example.com:5432/appdb"
        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": bad})
        assert SECRET not in str(exc_info.value)

    def test_one_slash_scheme_typo_not_leaked_in_error_display(self) -> None:
        class Config(DotEnvConfig):
            database_url: str = Field(min_length=999)

        bad = f"postgresql:/dbuser:{SECRET}@host/db"
        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"DATABASE_URL": bad})

        assert SECRET not in str(exc_info.value)
        assert "postgresql:/dbuser:***@host/db" in str(exc_info.value)

    def test_additional_credential_words_masked(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        for key in ("pin", "cvv", "cvc", "pat", "license", "dsn", "connection_string", "conn_str"):
            assert _is_sensitive_key(key), key

    def test_bare_oauth_code_masked_but_qualified_codes_preserved(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        assert _is_sensitive_key("code")  # OAuth authorization code
        for key in ("status_code", "country_code", "error_code", "zip_code"):
            assert not _is_sensitive_key(key), key

    def test_bare_key_param_masked(self) -> None:
        # ?key= is the standard Google-style API-key parameter.
        out = redact_url_password("https://maps.example.com/api?key=AIzaSyFAKE&region=us")
        assert "AIzaSyFAKE" not in out
        assert "region=us" in out

    def test_version_and_qualifier_suffixed_keys_masked(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        for key in (
            "api_key_v2beta",
            "access_key_v3_preview",
            "auth_token_v2",
            "api_secret_v2beta",
        ):
            assert _is_sensitive_key(key), key

    def test_path_params_component_masked(self) -> None:
        # urlparse splits ;-params off the last path segment — must be redacted too.
        out = redact_url_password("https://h/path;password=secret?q=1")
        assert "secret" not in out
        assert "q=1" in out

    def test_semicolon_subpair_inside_benign_value_masked(self) -> None:
        # Legacy ;-separated pair glued into a benign key's value.
        out = redact_url_password("https://h/p?db=0;password=s3cret&x=1")
        assert "s3cret" not in out
        assert "db=0" in out
        assert "x=1" in out

    def test_pass_and_auth_compounds_masked(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        for key in ("db_pass", "user_pass", "app-pass", "db_auth", "user_auth"):
            assert _is_sensitive_key(key), key

    def test_secret_word_lookalikes_still_benign(self) -> None:
        from dotenvmodel._redaction import _is_sensitive_key

        for key in ("bypass", "passenger", "compass", "authors", "oauth", "pinned", "keyword"):
            assert not _is_sensitive_key(key), key
