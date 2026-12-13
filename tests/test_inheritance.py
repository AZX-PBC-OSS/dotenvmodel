"""Tests for configuration inheritance."""

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import ClassVar, Literal

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    SecretStr,
    UnknownFieldError,
)


class TestInheritance:
    """Test configuration class inheritance."""

    def test_basic_inheritance(self) -> None:
        """Test child config inherits parent fields."""

        class BaseConfig(DotEnvConfig):
            host: str = Field(default="localhost")
            port: int = Field(default=8000)

        class AppConfig(BaseConfig):
            debug: bool = Field(default=False)

        config = AppConfig.load_from_dict({})
        assert config.host == "localhost"
        assert config.port == 8000
        assert config.debug is False

    def test_inheritance_with_override(self) -> None:
        """Test child can override parent field values."""

        class BaseConfig(DotEnvConfig):
            host: str = Field(default="localhost")
            port: int = Field(default=8000)

        class AppConfig(BaseConfig):
            port: int = Field(default=3000)  # Override parent default
            debug: bool = Field(default=False)

        config = AppConfig.load_from_dict({})
        assert config.host == "localhost"
        assert config.port == 3000  # Child default takes precedence
        assert config.debug is False

    def test_inheritance_with_prefix(self) -> None:
        """Test inheritance respects env_prefix."""

        class BaseConfig(DotEnvConfig):
            env_prefix = "APP_"
            host: str = Field(default="localhost")
            port: int = Field(default=8000)

        class AppConfig(BaseConfig):
            debug: bool = Field(default=False)

        config = AppConfig.load_from_dict(
            {
                "APP_HOST": "example.com",
                "APP_PORT": "9000",
                "APP_DEBUG": "true",
            }
        )
        assert config.host == "example.com"
        assert config.port == 9000
        assert config.debug is True

    def test_multiple_inheritance_levels(self) -> None:
        """Test multiple levels of inheritance."""

        class BaseConfig(DotEnvConfig):
            host: str = Field(default="localhost")

        class MiddleConfig(BaseConfig):
            port: int = Field(default=8000)

        class AppConfig(MiddleConfig):
            debug: bool = Field(default=False)

        config = AppConfig.load_from_dict({})
        assert config.host == "localhost"
        assert config.port == 8000
        assert config.debug is False

    def test_inheritance_with_validation(self) -> None:
        """Test inherited fields maintain validation constraints."""

        class BaseConfig(DotEnvConfig):
            port: int = Field(ge=1, le=65535)

        class AppConfig(BaseConfig):
            debug: bool = Field(default=False)

        # Valid value
        config = AppConfig.load_from_dict({"PORT": "8000"})
        assert config.port == 8000

        # Invalid value - should fail validation
        with pytest.raises(ConstraintViolationError):
            AppConfig.load_from_dict({"PORT": "99999"})

    def test_inheritance_preserves_field_metadata(self) -> None:
        """Test that field metadata (aliases, constraints) are preserved."""

        class BaseConfig(DotEnvConfig):
            db_url: str = Field(alias="DATABASE_URL")

        class AppConfig(BaseConfig):
            debug: bool = Field(default=False)

        config = AppConfig.load_from_dict({"DATABASE_URL": "postgresql://localhost/db"})
        assert config.db_url == "postgresql://localhost/db"

    def test_child_can_change_prefix(self) -> None:
        """Test child config can override parent's env_prefix."""

        class BaseConfig(DotEnvConfig):
            env_prefix = "BASE_"
            value: str = Field(default="base")

        class AppConfig(BaseConfig):
            env_prefix = "APP_"  # Override parent prefix
            other: str = Field(default="app")

        config = AppConfig.load_from_dict(
            {
                "APP_VALUE": "custom_value",
                "APP_OTHER": "custom_other",
            }
        )
        assert config.value == "custom_value"
        assert config.other == "custom_other"


class TestSensitiveInheritance:
    """``sensitive=True`` follows inheritance but not a fresh ``Field(...)``."""

    def test_inherited_field_keeps_masking(self) -> None:
        """A subclass that does not redeclare the field keeps the mask."""

        class BaseConfig(DotEnvConfig):
            token: str = Field(sensitive=True)

        class AppConfig(BaseConfig):
            other: str = Field(default="visible")

        rendered = repr(AppConfig.load_from_dict({"TOKEN": "hunter2-inherited"}))

        assert "token='**********'" in rendered
        assert "hunter2-inherited" not in rendered
        assert "other='visible'" in rendered

    def test_inherited_field_keeps_error_masking(self) -> None:
        """Constraint errors on an inherited sensitive field stay masked."""

        class BaseConfig(DotEnvConfig):
            token: str = Field(sensitive=True, min_length=100)

        class AppConfig(BaseConfig):
            pass

        with pytest.raises(ConstraintViolationError) as exc_info:
            AppConfig.load_from_dict({"TOKEN": "hunter2-inherited"})

        err = exc_info.value
        assert err.value == "**********"
        assert "hunter2-inherited" not in str(err)

    def test_fresh_field_redeclaration_resets_sensitive(self) -> None:
        """Redeclaring with a fresh ``Field(...)`` drops ``sensitive`` unless repeated."""

        class BaseConfig(DotEnvConfig):
            token: str = Field(sensitive=True)

        class AppConfig(BaseConfig):
            token: str = Field()

        config = AppConfig.load_from_dict({"TOKEN": "hunter2-reset"})

        assert "token='hunter2-reset'" in repr(config)

    def test_redeclaration_can_repeat_sensitive(self) -> None:
        """Passing ``sensitive=True`` again keeps the mask after redeclaration."""

        class BaseConfig(DotEnvConfig):
            token: str = Field(sensitive=True)

        class AppConfig(BaseConfig):
            token: str = Field(sensitive=True)

        rendered = repr(AppConfig.load_from_dict({"TOKEN": "hunter2-repeated"}))

        assert "token='**********'" in rendered
        assert "hunter2-repeated" not in rendered


class TestClassVarInheritance:
    """A `ClassVar` redeclaration replaces the inherited field with class state."""

    def test_subclass_classvar_removes_the_inherited_field(self) -> None:
        class BaseConfig(DotEnvConfig):
            token: str = Field(default="base")

        class AppConfig(BaseConfig):
            # Static checkers forbid changing a name's kind; the metaclass
            # supports it at runtime, which is the behaviour under test.
            token: ClassVar[str] = "class-state"  # type: ignore[assignment]  # ty: ignore[incompatible-attribute-override]

        assert "token" in BaseConfig.get_fields()
        assert "token" not in AppConfig.get_fields()
        assert AppConfig.token == "class-state"
        assert AppConfig.load_from_dict({"TOKEN": "ignored"}).token == "class-state"

    def test_subclass_can_replace_an_inherited_classvar_with_a_field(self) -> None:
        class BaseConfig(DotEnvConfig):
            token: ClassVar[str] = "class-state"

        class AppConfig(BaseConfig):
            # Static checkers forbid changing a name's kind; the metaclass
            # supports it at runtime, which is the behaviour under test.
            token: str = Field(default="field-default")  # type: ignore[assignment]  # ty: ignore[incompatible-attribute-override]

        assert "token" not in BaseConfig.get_fields()
        assert "token" in AppConfig.get_fields()
        assert AppConfig.load_from_dict({"TOKEN": "loaded"}).token == "loaded"

    def test_inherited_classvar_stays_class_state(self) -> None:
        class BaseConfig(DotEnvConfig):
            region: ClassVar[str] = "eu-west-1"
            host: str = Field(default="localhost")

        class AppConfig(BaseConfig):
            port: int = Field(default=8000)

        assert set(AppConfig.get_fields()) == {"host", "port"}
        assert AppConfig.region == "eu-west-1"


# The value each class-level knob is overridden with below. A knob added to
# `DotEnvConfig` joins this table and both builders that apply it.
_KNOB_OVERRIDES: dict[str, object] = {
    "env_prefix": "APP_",
    "strip_strings": True,
    "url_unquote_secrets": False,
    "interpolate_values": False,
    "allow_non_finite": False,
    "env_selector_var": "APP_ENV",
    "extra_policy": "forbid",
    "extra_policy_scope": "dotenv",
    "extra_ignored_vars": frozenset({"APP_LEGACY_FLAG"}),
    "extra_ignored_prefixes": frozenset({"APP_OTEL_"}),
    "cached_ttl": 30.0,
}


class _KnobSampleFields(DotEnvConfig):
    """The fields the knob-override builders share, so every spelling loads alike."""

    name: str = Field(default="")
    template: str = Field(default="")
    secret: SecretStr = Field(default=SecretStr(""))
    ratio: float = Field(default=1.0)


def _config_with_unannotated_knobs() -> type[_KnobSampleFields]:
    """Every knob overridden with the plain, annotation-free spelling."""

    class UnannotatedKnobs(_KnobSampleFields):
        env_prefix = "APP_"
        strip_strings = True
        url_unquote_secrets = False
        interpolate_values = False
        allow_non_finite = False
        env_selector_var = "APP_ENV"
        extra_policy = "forbid"
        extra_policy_scope = "dotenv"
        extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
        extra_ignored_prefixes = frozenset({"APP_OTEL_"})
        cached_ttl = 30.0

    return UnannotatedKnobs


def _config_with_classvar_knobs() -> type[_KnobSampleFields]:
    """Every knob overridden with its declared `ClassVar[...]` type."""

    class ClassVarKnobs(_KnobSampleFields):
        env_prefix: ClassVar[str] = "APP_"
        strip_strings: ClassVar[bool] = True
        url_unquote_secrets: ClassVar[bool] = False
        interpolate_values: ClassVar[bool] = False
        allow_non_finite: ClassVar[bool] = False
        env_selector_var: ClassVar[str | None] = "APP_ENV"
        extra_policy: ClassVar[Literal["ignore", "warn", "forbid"]] = "forbid"
        extra_policy_scope: ClassVar[Literal["all", "dotenv"]] = "dotenv"
        extra_ignored_vars: ClassVar[frozenset[str]] = frozenset({"APP_LEGACY_FLAG"})
        extra_ignored_prefixes: ClassVar[frozenset[str]] = frozenset({"APP_OTEL_"})
        cached_ttl: ClassVar[float | timedelta | None] = 30.0

    return ClassVarKnobs


_KNOB_OVERRIDE_BUILDERS = [
    pytest.param(_config_with_unannotated_knobs, id="unannotated"),
    pytest.param(_config_with_classvar_knobs, id="classvar"),
]


class TestClassLevelKnobOverrides:
    """Subclasses override `DotEnvConfig`'s class-level knobs as class state."""

    @pytest.mark.parametrize("build_config", _KNOB_OVERRIDE_BUILDERS)
    def test_override_spellings_are_class_state_not_fields(
        self, build_config: Callable[[], type[_KnobSampleFields]]
    ) -> None:
        config_cls = build_config()

        for knob, expected in _KNOB_OVERRIDES.items():
            assert getattr(config_cls, knob) == expected, knob
        assert set(_KNOB_OVERRIDES).isdisjoint(config_cls.get_fields())

    @pytest.mark.parametrize("build_config", _KNOB_OVERRIDE_BUILDERS)
    def test_every_overridden_policy_takes_effect_on_load(
        self, build_config: Callable[[], type[_KnobSampleFields]]
    ) -> None:
        config_cls = build_config()

        loaded = config_cls.load_from_dict(
            {
                "APP_NAME": "  padded  ",
                "APP_TEMPLATE": "${APP_BASE}/v1",
                "APP_SECRET": "p%40ss",
                "APP_RATIO": "1.5",
                "APP_LEGACY_FLAG": "on",
                "APP_OTEL_TRACE": "1",
            }
        )

        assert loaded.name == "padded"
        assert loaded.template == "${APP_BASE}/v1"
        assert loaded.secret.get_secret_value() == "p%40ss"
        assert loaded.ratio == 1.5

        with pytest.raises(UnknownFieldError):
            config_cls.load_from_dict({"APP_UNMODELLED": "1"})

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"APP_RATIO": "nan"})
        assert exc_info.value.constraint == "finite"

    @pytest.mark.parametrize("build_config", _KNOB_OVERRIDE_BUILDERS)
    def test_load_uses_selector_and_interpolation_overrides(
        self,
        build_config: Callable[[], type[_KnobSampleFields]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config_cls = build_config()
        for environment in ("dev", "prod"):
            (tmp_path / f".env.{environment}").write_text(
                f"APP_NAME={environment}\nAPP_TEMPLATE=${{APP_NAME}}/v1\n"
            )
        monkeypatch.setenv("APP_ENV", "prod")

        loaded = config_cls.load(env_dir=tmp_path, read_environ=False)

        assert loaded.name == "prod"
        assert loaded.template == "${APP_NAME}/v1"
        assert loaded.loaded_with().env == "prod"

    @pytest.mark.parametrize("build_config", _KNOB_OVERRIDE_BUILDERS)
    def test_extra_policy_scope_keeps_ambient_keys_out_of_the_scan(
        self,
        build_config: Callable[[], type[_KnobSampleFields]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config_cls = build_config()
        monkeypatch.setenv("APP_UNMODELLED", "1")

        # The strict policy still runs, but the overridden scope leaves the
        # ambient key out of it, so the load succeeds.
        loaded = config_cls.load(read_dotfiles=False)

        assert loaded.name == ""

    def test_legacy_instance_annotated_override_still_applies(self) -> None:
        """The earlier instance-annotated spelling still loads at runtime.

        It is no longer type-checked, so new code should use one of the two
        spellings above; existing configurations keep working.
        """

        class LegacyConfig(_KnobSampleFields):
            # Static checkers reject an instance-variable override of the
            # `ClassVar` declaration. The metaclass still reads the value, so
            # configurations written against the earlier spelling keep loading.
            strip_strings: bool = True  # pyright: ignore[reportIncompatibleVariableOverride]  # ty: ignore[incompatible-attribute-override]

        assert LegacyConfig.load_from_dict({"NAME": "  padded  "}).name == "padded"
