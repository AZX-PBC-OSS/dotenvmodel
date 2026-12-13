"""Tests for SecretStr security features."""

import pickle
from typing import override

import pytest

from dotenvmodel import DotEnvConfig, Field
from dotenvmodel.types import SecretStr
from tests.conftest import assert_secret_absent_from_chain


class TestSecretStrSecurity:
    """Test SecretStr security features."""

    def test_prevent_direct_attribute_access_old_name(self) -> None:
        """Test that direct _value attribute access is blocked."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field()

        config = Config.load_from_dict({"API_KEY": "super-secret"})

        # Old attribute name should not exist
        assert not hasattr(config.api_key, "_value")

    def test_prevent_direct_attribute_access_new_name(self) -> None:
        """Test that direct _secret attribute access is blocked (name mangling)."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field()

        config = Config.load_from_dict({"API_KEY": "super-secret"})

        # Direct _secret access should be blocked due to name mangling
        assert not hasattr(config.api_key, "_secret")

    def test_get_secret_value_works(self) -> None:
        """Test that get_secret_value() is the correct way to access the secret."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field()

        config = Config.load_from_dict({"API_KEY": "super-secret"})

        # Proper API should work
        assert config.api_key.get_secret_value() == "super-secret"

    def test_prevent_pickling(self) -> None:
        """Test that SecretStr cannot be pickled."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field()

        config = Config.load_from_dict({"API_KEY": "super-secret"})

        # Pickling should fail
        with pytest.raises(TypeError) as exc_info:
            pickle.dumps(config.api_key)

        assert "cannot be pickled" in str(exc_info.value)
        assert "security" in str(exc_info.value).lower()

    def test_pickle_guard_detaches_an_ambient_exception(self) -> None:
        secret = SecretStr("super-secret")

        try:
            raise ValueError("ambient failure containing super-secret")
        except ValueError:
            with pytest.raises(TypeError, match="cannot be pickled") as exc_info:
                pickle.dumps(secret)

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert_secret_absent_from_chain(exc_info.value, "super-secret")

    def test_prevent_modification(self) -> None:
        """Test that SecretStr is immutable."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field()

        config = Config.load_from_dict({"API_KEY": "super-secret"})

        # Attempting to modify should fail
        with pytest.raises(AttributeError) as exc_info:
            config.api_key.new_attr = "value"

        assert "immutable" in str(exc_info.value).lower()

    def test_prevent_deletion(self) -> None:
        """Test that attributes cannot be deleted."""
        secret = SecretStr("test")

        with pytest.raises(AttributeError) as exc_info:
            delattr(secret, "_SecretStr__secret")

        assert "immutable" in str(exc_info.value).lower()

    def test_name_mangling_is_applied(self) -> None:
        """Test that name mangling is properly applied to the secret attribute."""
        secret = SecretStr("test-value")

        # The mangled name should be accessible (for testing purposes)
        # but this is intentionally obscure
        assert hasattr(secret, "_SecretStr__secret")
        # Read via getattr: the name-mangled attribute is intentionally probed
        # dynamically (ty cannot resolve the mangled name statically).
        assert getattr(secret, "_SecretStr__secret") == "test-value"  # noqa: B009

        # But the unmangled name should not exist
        assert not hasattr(secret, "__secret")
        assert not hasattr(secret, "_secret")

    def test_config_dict_hides_secrets(self) -> None:
        """Test that secrets are hidden in config.dict() output."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field()
            public_value: str = Field()

        config = Config.load_from_dict(
            {
                "API_KEY": "super-secret",
                "PUBLIC_VALUE": "visible",
            }
        )

        config_dict = config.dict()
        # SecretStr object is in dict, but when converted to string it's hidden
        assert str(config_dict["api_key"]) == "**********"
        assert config_dict["public_value"] == "visible"

    def test_validation_error_hides_secret_value(self) -> None:
        """Test that SecretStr values are masked in validation error messages."""

        from dotenvmodel.exceptions import ConstraintViolationError

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(min_length=32)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"API_KEY": "short-secret"})

        error_msg = str(exc_info.value)
        assert "short-secret" not in error_msg
        assert "**********" in error_msg

    def test_whitespace_only_value_is_preserved(self) -> None:
        """A whitespace-only secret is real secret material, never an unset value."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(default="fallback")

        config = Config.load_from_dict({"API_KEY": "   "})
        assert config.api_key.get_secret_value() == "   "
        assert str(config.api_key) == "**********"

    def test_blankness_check_does_not_expose_plaintext(self) -> None:
        """is_blank() answers blankness without ever materializing the value."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field()

        config = Config.load_from_dict({"API_KEY": "super-secret-value"})
        blankness = config.api_key.is_blank()

        assert isinstance(blankness, bool)
        assert blankness is False
        # Masking is untouched: no call needed to get_secret_value(), and the
        # plaintext appears nowhere in the observable surface.
        assert str(config.api_key) == "**********"
        assert "super-secret-value" not in repr(config.api_key)

    def test_blankness_does_not_call_plaintext_accessor(self) -> None:
        """Blankness remains available when plaintext extraction is forbidden."""

        class GuardedSecret(SecretStr):
            @override
            def get_secret_value(self) -> str:
                raise AssertionError("get_secret_value() must not be called")

        assert GuardedSecret("\u2003").is_blank() is True
        assert GuardedSecret("token").is_blank() is False
