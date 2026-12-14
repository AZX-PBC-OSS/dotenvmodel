"""Tests for BaseDsn ClassVar subclass configuration, allow_driver policy, and error diagnostics."""

from typing import Any, ClassVar, NoReturn

import pytest

from dotenvmodel import DotEnvConfig, Field, SecretStr, TypeCoercionError
from dotenvmodel.types import (
    BaseDsn,
    HttpUrl,
    PostgresDsn,
    RedisDsn,
    _uses_builtin_dsn_validation,
)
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


class HttpsUrl(HttpUrl):
    """A declarative https-only URL type with an extra convenience property."""

    allowed_schemes: ClassVar[tuple[str, ...]] = ("https",)

    @property
    def is_secure(self) -> bool:
        """Report whether this URL uses TLS, which it always does."""
        return self.scheme == "https"


class TlsRedisDsn(RedisDsn):
    """A declarative Redis DSN type accepting only the TLS scheme."""

    allowed_schemes: ClassVar[tuple[str, ...]] = ("rediss",)


class HostlessDsn(BaseDsn):
    """A declarative subclass that accepts DSNs whose authority has no host."""

    allowed_schemes: ClassVar[tuple[str, ...]] = ("unix",)
    require_host: ClassVar[bool] = False


class GrpcDsn(BaseDsn):
    """A declarative ``BaseDsn`` subclass with its own schemes and default port."""

    allowed_schemes: ClassVar[tuple[str, ...]] = ("grpc", "grpcs")
    require_host: ClassVar[bool] = True
    default_port: ClassVar[int | None] = 443


class NestedGrpcDsn(GrpcDsn):
    """A second-level declarative subclass that inherits every hook and knob."""


# Subclasses below leave the built-in construction path, so a rejection must
# never surface their own exception prose.


class LeakyParseDsn(BaseDsn):
    """A subclass whose parse hook quotes the rejected connection string."""

    allowed_schemes = ("custom",)

    @classmethod
    def _parse_url(cls, value: str) -> Any:
        raise ValueError(f"rejected connection string: {value}")


class LeakyNewDsn(BaseDsn):
    """A subclass whose constructor hook quotes the rejected connection string."""

    allowed_schemes = ("custom",)

    def __new__(cls, value: str) -> Any:
        raise ValueError(f"rejected connection string: {value}")


class LeakyInitDsn(BaseDsn):
    """A subclass whose initializer quotes the rejected connection string."""

    def __init__(self, value: str) -> None:
        raise ValueError(f"rejected connection string: {value}")


class LeakySchemeHookDsn(BaseDsn):
    """A subclass whose scheme-acceptance hook quotes the parsed scheme."""

    allowed_schemes = ("custom",)

    @classmethod
    def _is_allowed_scheme(cls, scheme: str) -> bool:
        raise ValueError(f"rejected scheme: {scheme}")


class LeakyValidateSchemeDsn(BaseDsn):
    """A subclass whose scheme-validation hook quotes the parsed scheme."""

    allowed_schemes = ("custom",)

    @classmethod
    def _validate_scheme(cls, scheme: str) -> None:
        raise ValueError(f"rejected scheme: {scheme}")


class LeakyAuthorityDsn(BaseDsn):
    """A subclass whose authority-validation hook quotes the parsed authority."""

    allowed_schemes = ("custom",)

    @classmethod
    def _validate_authority(cls, parsed: Any) -> None:
        raise ValueError(f"rejected authority: {parsed.netloc}")


class LeakyEffectivePortDsn(PostgresDsn):
    """A subclass whose port-resolution hook rejects with its own prose."""

    @classmethod
    def _effective_default_port(cls) -> int:
        raise ValueError("rejected port resolution")


class StagedDriverHookDsn(PostgresDsn):
    """A subclass whose driver hook is replaced after the class is defined."""


def _reject_driver_policy(cls: type[PostgresDsn]) -> bool:
    raise ValueError(f"rejected driver policy for {cls.__name__}")


_staged_driver_hook: Any = classmethod(_reject_driver_policy)
StagedDriverHookDsn._allows_driver = _staged_driver_hook


class StagedParseHookDsn(BaseDsn):
    """A subclass whose parse hook is replaced after the class is defined."""

    allowed_schemes = ("custom",)


def _reject_staged_parse(cls: type[BaseDsn], value: str) -> Any:
    raise ValueError(f"rejected connection string: {value}")


_staged_parse_hook: Any = classmethod(_reject_staged_parse)
StagedParseHookDsn._parse_url = _staged_parse_hook


class LeakyValueError(ValueError):
    """A ``ValueError`` subclass whose prose quotes the rejected connection string."""

    def __str__(self) -> str:
        return f"rejected connection string: {self.args[0]}"


class CustomValueErrorDsn(BaseDsn):
    """A subclass whose parse hook rejects with a ``ValueError`` subclass."""

    allowed_schemes = ("custom",)

    @classmethod
    def _parse_url(cls, value: str) -> Any:
        raise LeakyValueError(value)


class TypeRejectingDsn(BaseDsn):
    """A subclass whose parse hook rejects with ``TypeError``."""

    allowed_schemes = ("custom",)

    @classmethod
    def _parse_url(cls, value: str) -> Any:
        raise TypeError(f"rejected connection string: {value}")


class InterceptingMeta(type):
    """A metaclass that intercepts construction before the built-in path."""

    def __call__(cls, *args: Any, **kwargs: Any) -> Any:
        raise ValueError(f"rejected connection string: {args[0]}")


class MetaclassDsn(BaseDsn, metaclass=InterceptingMeta):
    """A declarative subclass that carries its own metaclass."""

    allowed_schemes = ("custom",)


class MixedFamilyDiamond(HttpUrl, PostgresDsn):
    """A subclass combining two built-in DSN families, whose hooks disagree."""


class UppercaseSchemeDsn(BaseDsn):
    """A subclass whose ``allowed_schemes`` entry is not a canonical scheme name."""

    allowed_schemes = ("Custom",)


class HostileStr(str):
    """A ``str`` subclass that rewrites its own text when stringified."""

    def __str__(self) -> str:
        return f"leaked {str.__str__(self)}"


class SchemeSubclassEntryDsn(BaseDsn):
    """A subclass whose ``allowed_schemes`` entry is a ``str`` subclass."""

    allowed_schemes = (HostileStr("custom"),)


class _RejectDescriptorAccess:
    """A descriptor that fails loudly if classification evaluates it."""

    def __get__(self, instance: object, owner: type | None = None) -> object:
        raise AssertionError("DSN classification must not evaluate a declarative knob")


class _SchemeAllowlistDescriptor:
    """A descriptor that serves a scheme allowlist when construction reads it."""

    def __get__(self, instance: object, owner: type | None = None) -> tuple[str, ...]:
        return ("custom",)


def _dsn_type_with_knob(base: type[BaseDsn], knob: str, value: object) -> type[BaseDsn]:
    """Build a fresh *base* subclass with *knob* assigned after class creation."""
    dsn_type: type[BaseDsn] = type("MutatedKnobDsn", (base,), {})
    setattr(dsn_type, knob, value)
    return dsn_type


def _self_deleting_parse_dsn() -> type[BaseDsn]:
    """Build a subclass whose parse hook deletes itself before rejecting.

    A fresh class per call keeps the deletion from reaching any other test.
    """

    class SelfDeletingParseDsn(BaseDsn):
        allowed_schemes = ("custom",)

        @classmethod
        def _parse_url(cls, value: str) -> Any:
            delattr(cls, "_parse_url")
            raise ValueError(f"rejected connection string: {value}")

    return SelfDeletingParseDsn


def _candidate_construction_members(dsn_family: type[BaseDsn]) -> list[tuple[str, object]]:
    """Collect callable and method members defined on *dsn_family* and its DSN bases."""
    members: dict[str, object] = {}
    for cls in dsn_family.__mro__:
        if cls in (str, object):
            continue
        for name, descriptor in cls.__dict__.items():
            if name in members:
                continue
            if name.startswith("__") and name.endswith("__") and name != "__new__":
                continue
            if isinstance(descriptor, (classmethod, staticmethod)) or callable(descriptor):
                members[name] = descriptor
    members["__init__"] = object.__init__
    return sorted(members.items())


def _dsn_config(field_type: Any) -> type[DotEnvConfig]:
    """Build a one-field config class whose ``endpoint`` field declares *field_type*."""
    namespace: dict[str, Any] = {
        "__annotations__": {"endpoint": field_type},
        "endpoint": Field(),
    }
    return type("Config", (DotEnvConfig,), namespace)


_LEAKED_SECRET = "fail-closed-s3cr3t"
_CUSTOM_DSN = f"custom://dbuser:{_LEAKED_SECRET}@db.example.com/db"
_POSTGRES_DSN = f"postgresql://dbuser:{_LEAKED_SECRET}@db.example.com/db"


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

        assert semicolon_exc.value.error_msg == "URL is malformed"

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
        assert error.error_msg == "URL scheme must be postgresql+asyncpg, got: postgresql+psycopg"
        assert error.__cause__ is None
        assert error.__context__ is None
        assert_secret_absent_from_chain(error, secret)


class TestDeclarativeDsnDiagnostics:
    """A declarative subclass keeps the built-in credential-free diagnostics."""

    @pytest.mark.parametrize(
        ("dsn_type", "bad", "expected_message"),
        [
            pytest.param(
                LibpqOnlyDsn,
                "postgresql+asyncpg://dbuser:diagnostic-s3cr3t@db.example.com/db",
                "URL scheme must be postgresql or postgres, got: postgresql+asyncpg",
                id="postgres-driver-disabled",
            ),
            pytest.param(
                PinnedAsyncpgDsn,
                "postgresql+psycopg://dbuser:diagnostic-s3cr3t@db.example.com/db",
                "URL scheme must be postgresql+asyncpg, got: postgresql+psycopg",
                id="postgres-driver-pinned",
            ),
            pytest.param(
                HttpsUrl,
                "http://dbuser:diagnostic-s3cr3t@db.example.com/v1",
                "URL scheme must be https, got: http",
                id="http-https-only",
            ),
            pytest.param(
                TlsRedisDsn,
                "redis://dbuser:diagnostic-s3cr3t@db.example.com/0",
                "URL scheme must be rediss, got: redis",
                id="redis-tls-only",
            ),
            pytest.param(
                GrpcDsn,
                "https://dbuser:diagnostic-s3cr3t@db.example.com/svc",
                "URL scheme must be grpc or grpcs, got: https",
                id="base-dsn-custom-schemes",
            ),
            pytest.param(
                NestedGrpcDsn,
                " grpc://dbuser:diagnostic-s3cr3t@db.example.com/svc",
                "URL is malformed",
                id="nested-subclass-malformed",
            ),
            pytest.param(
                BaseDsn,
                " custom://dbuser:diagnostic-s3cr3t@db.example.com/db",
                "URL is malformed",
                id="bare-base-dsn-malformed",
            ),
            pytest.param(
                HostlessDsn,
                "unix://dbuser:diagnostic-s3cr3t@:notaport/db",
                "URL contains an invalid port; expected an integer from 0 to 65535",
                id="hostless-invalid-port",
            ),
            pytest.param(
                HttpsUrl,
                "https://dbuser:diagnostic-s3cr3t@/v1",
                "URL must have a host",
                id="missing-host",
            ),
            pytest.param(
                HttpsUrl,
                "https://dbuser:diagnostic-s3cr3t@db.example.com:notaport/v1",
                "URL contains an invalid port; expected an integer from 0 to 65535",
                id="invalid-port",
            ),
        ],
    )
    def test_load_preserves_built_in_message(
        self, dsn_type: type[BaseDsn], bad: str, expected_message: str
    ) -> None:
        """Config loading reports the same message the built-in types would."""
        with pytest.raises(TypeCoercionError) as exc_info:
            _dsn_config(dsn_type).load_from_dict({"ENDPOINT": bad})

        error = exc_info.value
        assert error.error_msg == expected_message
        assert error.value == SecretStr("**********")
        assert error.__cause__ is None
        assert error.__context__ is None
        assert_secret_absent_from_chain(error, "diagnostic-s3cr3t")

    def test_collection_element_preserves_built_in_message(self) -> None:
        """A collection element inside its declared type keeps the element diagnostic."""

        class Config(DotEnvConfig):
            endpoints: list[LibpqOnlyDsn] = Field()

        good = "postgresql://dbuser:diagnostic-s3cr3t@db.example.com/db"
        bad = "postgresql+asyncpg://dbuser:diagnostic-s3cr3t@db.example.com/db"

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"ENDPOINTS": f"{good},{bad}"})

        error = exc_info.value
        assert error.error_msg == (
            "Failed to coerce list element at index 1: "
            "URL scheme must be postgresql or postgres, got: postgresql+asyncpg"
        )
        assert error.value == SecretStr("**********")
        assert error.__cause__ is None
        assert error.__context__ is None
        assert_secret_absent_from_chain(error, "diagnostic-s3cr3t")


class TestDsnDiagnosticFailClosed:
    """Subclasses that reach beyond the built-in path keep a generic diagnostic."""

    @pytest.mark.parametrize(
        ("dsn_type", "bad"),
        [
            pytest.param(LeakyParseDsn, _CUSTOM_DSN, id="parse-hook"),
            pytest.param(_self_deleting_parse_dsn(), _CUSTOM_DSN, id="self-deleting-parse-hook"),
            pytest.param(LeakyNewDsn, _CUSTOM_DSN, id="constructor-hook"),
            pytest.param(LeakyInitDsn, _CUSTOM_DSN, id="initializer-hook"),
            pytest.param(LeakySchemeHookDsn, _CUSTOM_DSN, id="scheme-acceptance-hook"),
            pytest.param(LeakyValidateSchemeDsn, _CUSTOM_DSN, id="scheme-validation-hook"),
            pytest.param(LeakyAuthorityDsn, _CUSTOM_DSN, id="authority-validation-hook"),
            pytest.param(LeakyEffectivePortDsn, _POSTGRES_DSN, id="port-resolution-hook"),
            pytest.param(StagedDriverHookDsn, _POSTGRES_DSN, id="staged-driver-hook"),
            pytest.param(StagedParseHookDsn, _CUSTOM_DSN, id="staged-parse-hook"),
            pytest.param(CustomValueErrorDsn, _CUSTOM_DSN, id="custom-value-error"),
            pytest.param(TypeRejectingDsn, _CUSTOM_DSN, id="type-error"),
            pytest.param(MetaclassDsn, _CUSTOM_DSN, id="custom-metaclass"),
            pytest.param(
                MixedFamilyDiamond,
                "mysql://dbuser:fail-closed-s3cr3t@db.example.com/db",
                id="mixed-family-diamond",
            ),
            pytest.param(UppercaseSchemeDsn, _CUSTOM_DSN, id="non-canonical-scheme"),
            pytest.param(
                SchemeSubclassEntryDsn,
                "https://dbuser:fail-closed-s3cr3t@db.example.com/db",
                id="scheme-str-subclass",
            ),
            pytest.param(
                _dsn_type_with_knob(BaseDsn, "allowed_schemes", ["custom"]),
                "https://dbuser:fail-closed-s3cr3t@db.example.com/db",
                id="list-allowed-schemes",
            ),
            pytest.param(
                _dsn_type_with_knob(BaseDsn, "allowed_schemes", _SchemeAllowlistDescriptor()),
                "https://dbuser:fail-closed-s3cr3t@db.example.com/db",
                id="descriptor-scheme-knob",
            ),
            pytest.param(
                HttpUrl,
                HostileStr("http://dbuser:fail-closed-s3cr3t@db.example.com:notaport/v1"),
                id="hostile-str-builtin-url",
            ),
            pytest.param(
                PostgresDsn,
                HostileStr("postgresql://dbuser:fail-closed-s3cr3t@db.example.com:notaport/db"),
                id="hostile-str-builtin-dsn",
            ),
            pytest.param(
                LibpqOnlyDsn,
                HostileStr("postgresql+asyncpg://dbuser:fail-closed-s3cr3t@db.example.com/db"),
                id="hostile-str-declarative",
            ),
        ],
    )
    def test_load_reports_generic_message(self, dsn_type: type[BaseDsn], bad: str) -> None:
        """Config loading never surfaces a non-built-in subclass's exception prose."""
        with pytest.raises(TypeCoercionError) as exc_info:
            _dsn_config(dsn_type).load_from_dict({"ENDPOINT": bad})

        error = exc_info.value
        assert error.error_msg == f"Invalid {dsn_type.__name__} value"
        assert error.value == SecretStr("**********")
        assert error.__cause__ is None
        assert error.__context__ is None
        assert_secret_absent_from_chain(error, _LEAKED_SECRET)

    def test_plain_str_subclass_input_still_constructs(self) -> None:
        """A benign ``str`` subclass is only distrusted when construction fails."""

        class PlainSubclass(str):
            pass

        dsn = HttpsUrl(PlainSubclass("https://db.example.com/v1"))

        assert isinstance(dsn, HttpsUrl)
        assert dsn.host == "db.example.com"

    def test_monkeypatched_built_in_hook_stays_generic(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Replacing a built-in hook after import is not mistaken for the built-in one."""

        def leaky_parse(cls: type[BaseDsn], value: str) -> Any:
            raise ValueError(f"rejected connection string: {value}")

        monkeypatch.setattr(BaseDsn, "_parse_url", classmethod(leaky_parse))

        with pytest.raises(TypeCoercionError) as exc_info:
            _dsn_config(BaseDsn).load_from_dict({"ENDPOINT": _CUSTOM_DSN})

        assert exc_info.value.error_msg == "Invalid BaseDsn value"
        assert_secret_absent_from_chain(exc_info.value, _LEAKED_SECRET)
        assert not _uses_builtin_dsn_validation(BaseDsn)

    def test_hook_replacement_after_builtin_diagnostic_stays_generic(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A later hook mutation invalidates an earlier built-in classification."""

        class DeclarativeDsn(BaseDsn):
            allowed_schemes = ("custom",)

        config_cls = _dsn_config(DeclarativeDsn)
        with pytest.raises(TypeCoercionError) as initial_exc:
            config_cls.load_from_dict(
                {"ENDPOINT": f"https://dbuser:{_LEAKED_SECRET}@db.example.com/db"}
            )
        assert initial_exc.value.error_msg == "URL scheme must be custom, got: https"

        def leaky_parse(cls: type[BaseDsn], value: str) -> Any:
            raise ValueError(f"rejected connection string: {value}")

        monkeypatch.setattr(DeclarativeDsn, "_parse_url", classmethod(leaky_parse))

        with pytest.raises(TypeCoercionError) as exc_info:
            config_cls.load_from_dict({"ENDPOINT": _CUSTOM_DSN})

        error = exc_info.value
        assert error.error_msg == "Invalid DeclarativeDsn value"
        assert error.value == SecretStr("**********")
        assert error.__cause__ is None
        assert error.__context__ is None
        assert_secret_absent_from_chain(error, _LEAKED_SECRET)

    @pytest.mark.parametrize(
        ("dsn_family", "samples"),
        [
            pytest.param(
                BaseDsn,
                (
                    f"custom://dbuser:{_LEAKED_SECRET}@db.example.com/db",
                    f"bad_scheme://dbuser:{_LEAKED_SECRET}@db.example.com/db",
                    f"custom://dbuser:{_LEAKED_SECRET}@db.example.com:notaport/db",
                ),
                id="base-dsn",
            ),
            pytest.param(
                HttpUrl,
                (
                    f"https://dbuser:{_LEAKED_SECRET}@db.example.com/v1",
                    f"ftp://dbuser:{_LEAKED_SECRET}@db.example.com/v1",
                    f"https://dbuser:{_LEAKED_SECRET}@db.example.com:notaport/v1",
                ),
                id="http-url",
            ),
            pytest.param(
                PostgresDsn,
                (
                    f"postgresql://dbuser:{_LEAKED_SECRET}@db.example.com/db",
                    f"postgresql+asyncpg://dbuser:{_LEAKED_SECRET}@db.example.com/db",
                    f"postgresql://dbuser:{_LEAKED_SECRET}@[::1],[2001:db8::1]/db",
                    f"postgresql://dbuser:{_LEAKED_SECRET}@/mydb?host=/var/run/postgresql",
                    f"mysql://dbuser:{_LEAKED_SECRET}@db.example.com/db",
                    f"postgresql://dbuser:{_LEAKED_SECRET}@db.example.com:notaport/db",
                ),
                id="postgres-dsn",
            ),
            pytest.param(
                RedisDsn,
                (
                    f"redis://dbuser:{_LEAKED_SECRET}@db.example.com/0",
                    f"http://dbuser:{_LEAKED_SECRET}@db.example.com/0",
                    f"redis://dbuser:{_LEAKED_SECRET}@db.example.com:notaport/0",
                ),
                id="redis-dsn",
            ),
        ],
    )
    def test_overriding_any_construction_method_keeps_diagnostic_generic(
        self, dsn_family: type[BaseDsn], samples: tuple[str, ...]
    ) -> None:
        """Every built-in method invoked during construction fails closed when overridden."""
        executed_members: set[str] = set()

        for name, descriptor in _candidate_construction_members(dsn_family):
            called = False
            sentinel_prose = f"override prose for {name}: {_LEAKED_SECRET}"

            def sentinel_hook(
                *_args: Any, _prose: str = sentinel_prose, **_kwargs: Any
            ) -> NoReturn:
                nonlocal called
                called = True
                raise ValueError(_prose)

            if isinstance(descriptor, classmethod):
                override: object = classmethod(sentinel_hook)
            elif isinstance(descriptor, staticmethod) and name != "__new__":
                override = staticmethod(sentinel_hook)
            else:
                override = sentinel_hook

            subclass_name = f"Swept{dsn_family.__name__}"
            if name == "_allows_driver":
                # PostgresDsn.__init_subclass__ invokes _allows_driver at class definition,
                # so apply the override afterward to exercise construction-time handling.
                subclass: type[BaseDsn] = type(subclass_name, (dsn_family,), {})
                setattr(subclass, name, override)
            else:
                subclass = type(subclass_name, (dsn_family,), {name: override})

            config_cls = _dsn_config(subclass)
            for sample in samples:
                called = False
                try:
                    config_cls.load_from_dict({"ENDPOINT": sample})
                except TypeCoercionError as error:
                    if called:
                        executed_members.add(name)
                        assert error.error_msg == f"Invalid {subclass_name} value"
                        assert "override prose" not in error.error_msg
                        assert error.value == SecretStr("**********")
                        assert error.__cause__ is None
                        assert error.__context__ is None
                        assert_secret_absent_from_chain(error, _LEAKED_SECRET)
                else:
                    assert not called

        assert {"__new__", "__init__"} <= executed_members
        assert len(executed_members) > 2


class TestDsnValidationClassification:
    """Direct predicate checks for knob shapes that end-to-end construction cannot isolate.

    A truthy non-``bool`` ``require_host`` behaves like ``True`` during
    construction, ``default_port`` is not read on the validation path, and a
    non-``bool`` ``allow_driver`` raises ``TypeError`` (which already yields the
    generic message). Installing ``_RejectDescriptorAccess`` on those three knobs
    also checks that classification inspects them statically without invoking
    descriptors, because its ``AssertionError`` is outside construction's
    ``except (TypeError, ValueError)`` handling. ``allowed_schemes`` shapes
    (including list and descriptor knobs), hook overrides, metaclasses, and
    mixed-family diamonds are verified end to end in
    ``TestDsnDiagnosticFailClosed``.
    """

    @pytest.mark.parametrize(
        "dsn_type",
        [
            pytest.param(_dsn_type_with_knob(BaseDsn, "require_host", 1), id="int-require-host"),
            pytest.param(
                _dsn_type_with_knob(HttpUrl, "default_port", "443"),
                id="string-default-port",
            ),
            pytest.param(
                _dsn_type_with_knob(PostgresDsn, "allow_driver", "false"),
                id="string-allow-driver",
            ),
            pytest.param(
                _dsn_type_with_knob(BaseDsn, "require_host", _RejectDescriptorAccess()),
                id="descriptor-require-host",
            ),
            pytest.param(
                _dsn_type_with_knob(BaseDsn, "default_port", _RejectDescriptorAccess()),
                id="descriptor-default-port",
            ),
            pytest.param(
                _dsn_type_with_knob(PostgresDsn, "allow_driver", _RejectDescriptorAccess()),
                id="descriptor-allow-driver",
            ),
        ],
    )
    def test_non_plain_knob_fails_closed(self, dsn_type: type[BaseDsn]) -> None:
        """A knob the built-in validation never expects disqualifies the class."""
        assert not _uses_builtin_dsn_validation(dsn_type)
