"""Tests for configuration inheritance."""

from typing import ClassVar

import pytest

from dotenvmodel import ConstraintViolationError, DotEnvConfig, Field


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
