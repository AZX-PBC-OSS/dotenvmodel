"""Tests for BaseDsn ClassVar subclass configuration and PostgresDsn.allow_driver policy."""

from typing import Any, ClassVar

import pytest

from dotenvmodel import DotEnvConfig, Field, TypeCoercionError
from dotenvmodel.types import BaseDsn, PostgresDsn
from tests.conftest import assert_secret_absent_from_chain


class LibpqOnlyDsn(PostgresDsn):
    """A PostgreSQL DSN that accepts only the explicit libpq schemes."""

    allow_driver = False


class PinnedAsyncpgDsn(PostgresDsn):
    """A PostgreSQL DSN pinned to SQLAlchemy's asyncpg driver."""

    allowed_schemes: ClassVar[tuple[str, ...]] = ("postgresql+asyncpg",)
    default_port: ClassVar[int | None] = None
    allow_driver: ClassVar[bool] = False


class DriverGrammarOnlyDsn(PostgresDsn):
    """A PostgreSQL DSN whose only accepted forms are wildcard driver schemes."""

    allowed_schemes = ()


class RejectAllSchemesDsn(PostgresDsn):
    """A PostgreSQL DSN with an empty allowlist and the driver wildcard disabled."""

    allowed_schemes = ()
    allow_driver = False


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


class TestDsnSubclassConfiguration:
    """Custom DSN subclasses configured with ClassVar-annotated class knobs."""

    def test_annotated_subclasses_load_decoded_components(self) -> None:
        """ClassVar knobs, decoded components, and the fragment compose through config."""

        class QueueDsn(BaseDsn):
            allowed_schemes: ClassVar[tuple[str, ...]] = ("queue",)
            require_host: ClassVar[bool] = True
            default_port: ClassVar[int | None] = 7100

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
