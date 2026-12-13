"""Tests for error messages and edge cases."""

import logging
import warnings
from typing import Any

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    MissingFieldError,
    MultipleValidationErrors,
    Required,
    SecretStr,
    TypeCoercionError,
    UnknownFieldError,
    ValidationError,
)


class TestErrorMessages:
    """Test error message formatting."""

    def test_missing_field_error_message(self) -> None:
        """Test MissingFieldError message format."""

        class Config(DotEnvConfig):
            api_key: str = Required

        with pytest.raises(MissingFieldError) as exc_info:
            Config.load_from_dict({})

        error_msg = str(exc_info.value)
        assert "MissingFieldError" in error_msg
        assert "api_key" in error_msg
        assert "API_KEY" in error_msg
        assert "not set" in error_msg.lower()
        assert "Hint:" in error_msg

    def test_type_coercion_error_message(self) -> None:
        """Test TypeCoercionError message format."""

        class Config(DotEnvConfig):
            port: int = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"PORT": "not-a-number"})

        error_msg = str(exc_info.value)
        assert "TypeCoercionError" in error_msg
        assert "port" in error_msg
        assert "int" in error_msg.lower()
        assert "not-a-number" in error_msg
        assert "PORT" in error_msg

    def test_constraint_violation_error_message(self) -> None:
        """Test ConstraintViolationError message format."""

        class Config(DotEnvConfig):
            port: int = Field(ge=1, le=65535)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"PORT": "99999"})

        error_msg = str(exc_info.value)
        assert "ConstraintViolationError" in error_msg
        assert "port" in error_msg
        assert "99999" in error_msg
        assert "le=65535" in error_msg
        assert "less than or equal" in error_msg.lower()

    def test_multiple_validation_errors_message(self) -> None:
        """Test MultipleValidationErrors message format."""

        class Config(DotEnvConfig):
            api_key: str = Required
            database_url: str = Required
            port: int = Field(ge=1, le=65535)

        with pytest.raises(MultipleValidationErrors) as exc_info:
            Config.load_from_dict({"PORT": "99999"})

        error_msg = str(exc_info.value)
        assert "ValidationError" in error_msg
        # Should list multiple errors
        assert "1." in error_msg
        assert "2." in error_msg
        assert "api_key" in error_msg.lower() or "API_KEY" in error_msg
        assert "database_url" in error_msg.lower() or "DATABASE_URL" in error_msg

    def test_validation_error_base_class(self) -> None:
        """Test ValidationError base class."""
        error = ValidationError(
            field_name="test_field",
            value="bad_value",
            error_msg="Something went wrong",
            field_type=str,
            env_var_name="TEST_FIELD",
        )

        error_msg = str(error)
        assert "test_field" in error_msg
        assert "bad_value" in error_msg
        assert "Something went wrong" in error_msg
        assert "TEST_FIELD" in error_msg

    def test_optional_field_type_rendering_preserves_inner_type_and_redacts_literal(self) -> None:
        """typing.Optional[T] and T | None render T | None, never bare Optional or Literal values."""
        import typing

        legacy_optional = typing.Optional[int]  # noqa: UP045  # Explicitly testing legacy Optional spelling.
        pipe_optional = int | None
        secret_literal = typing.Optional[typing.Literal["top-secret-token"]]  # noqa: UP045  # Explicitly testing legacy Optional spelling.

        for field_type in (legacy_optional, pipe_optional):
            missing = MissingFieldError("port", field_type=field_type, env_var_name="PORT")
            coercion = TypeCoercionError("port", "bad", "not an int", field_type=field_type)
            validation = ValidationError("port", "bad", "invalid", field_type=field_type)
            assert "Field type: int | None" in str(missing)
            assert "to type int | None." in str(coercion)
            assert "Expected type: int | None" in str(validation)

        literal_err = TypeCoercionError("token", "**********", "invalid", field_type=secret_literal)
        assert "to type Literal | None." in str(literal_err)
        assert "top-secret-token" not in str(literal_err)


class TestSafeMessageFlag:
    """The sensitive-field message opt-in is stored but off by default."""

    def test_defaults_to_false_on_both_error_types(self) -> None:
        error = ValidationError(field_name="token", value=None, error_msg="rejected")
        violation = ConstraintViolationError(
            field_name="token", value=None, constraint="rule", error_msg="rejected"
        )

        assert error.safe_message is False
        assert violation.safe_message is False

    def test_true_is_stored_on_both_error_types(self) -> None:
        error = ValidationError(
            field_name="token", value=None, error_msg="rejected", safe_message=True
        )
        violation = ConstraintViolationError(
            field_name="token",
            value=None,
            constraint="rule",
            error_msg="rejected",
            safe_message=True,
        )

        assert error.safe_message is True
        assert violation.safe_message is True

    @pytest.mark.parametrize(
        "safe_message",
        [1, 0, "true", "", None, 1.0],
        ids=["int-one", "int-zero", "string", "empty-string", "none", "float"],
    )
    def test_rejects_non_bool_at_construction(self, safe_message: Any) -> None:
        """A truthy non-bool would fail open, so the flag is rejected outright."""
        with pytest.raises(TypeError, match="safe_message must be a bool"):
            ValidationError(
                field_name="token",
                value=None,
                error_msg="rejected",
                safe_message=safe_message,
            )

        with pytest.raises(TypeError, match="safe_message must be a bool"):
            ConstraintViolationError(
                field_name="token",
                value=None,
                constraint="rule",
                error_msg="rejected",
                safe_message=safe_message,
            )


class TestFieldEdgeCases:
    """Test edge cases in field definitions."""

    def test_field_with_both_default_and_factory_raises(self) -> None:
        """Test that Field raises error if both default and default_factory provided."""
        with pytest.raises(ValueError) as exc_info:
            Field(default="test", default_factory=list)

        assert "both 'default' and 'default_factory'" in str(exc_info.value).lower()

    def test_field_ellipsis_treated_as_required(self) -> None:
        """Test that Field(...) is treated as required."""

        class Config(DotEnvConfig):
            value: str = Field(...)

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({})

    def test_field_info_repr(self) -> None:
        """Test FieldInfo repr."""
        from dotenvmodel.fields import FieldInfo

        field = FieldInfo(
            default="test",
            alias="TEST_ALIAS",
            description="Test field",
            ge=1,
            le=100,
            min_length=5,
            max_length=50,
            regex=r"^\w+$",
            choices=["a", "b", "c"],
        )

        repr_str = repr(field)
        assert "FieldInfo" in repr_str
        assert "default='test'" in repr_str
        assert "alias='TEST_ALIAS'" in repr_str
        assert "ge=1" in repr_str
        assert "le=100" in repr_str


class TestCollectionEdgeCases:
    """Test edge cases in collection type coercion."""

    def test_list_coercion_error_in_element(self) -> None:
        """Test list coercion error when element fails."""

        class Config(DotEnvConfig):
            ports: list[int] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"PORTS": "8000,not-a-number,9000"})

        error_msg = str(exc_info.value)
        assert "Failed to coerce list element" in error_msg
        assert "not-a-number" in error_msg

    def test_dict_missing_equals_sign(self) -> None:
        """Test dict coercion error when pair missing '='."""

        class Config(DotEnvConfig):
            headers: dict[str, str] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"HEADERS": "key1=value1,invalid_pair"})

        error_msg = str(exc_info.value)
        assert "Expected 'key=value'" in error_msg

    def test_dict_coercion_error_in_key_or_value(self) -> None:
        """Test dict coercion error when key/value fails."""

        class Config(DotEnvConfig):
            mapping: dict[int, int] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"MAPPING": "1=100,bad=200"})

        error_msg = str(exc_info.value)
        assert "Failed to coerce dict pair" in error_msg

    def test_list_without_type_args(self) -> None:
        """Test list without type arguments defaults to str."""

        class Config(DotEnvConfig):
            items: list[str] = Field()  # list without args not supported in Python 3.12+

        config = Config.load_from_dict({"ITEMS": "a,b,c"})
        assert config.items == ["a", "b", "c"]


class TestMetaclassEdgeCases:
    """Test edge cases in metaclass field discovery."""

    def test_private_attributes_ignored(self) -> None:
        """Test that private attributes (starting with _) are ignored."""

        class Config(DotEnvConfig):
            _internal: str = "private"
            public: str = Field(default="public")

        config = Config.load_from_dict({})
        assert config.public == "public"
        # _internal should not be processed as a field
        assert "_internal" not in config._fields

    def test_field_without_type_hint_ignored(self) -> None:
        """Test that fields without type hints are handled."""

        class Config(DotEnvConfig):
            # This has a type hint, should work
            typed_field: str = Field(default="test")

        config = Config.load_from_dict({})
        assert config.typed_field == "test"

    def test_optional_field_auto_none_in_metaclass(self) -> None:
        """Test that Optional fields get auto None default in metaclass."""

        class Config(DotEnvConfig):
            # No explicit default, but Optional should default to None
            value: str | None = Field()

        config = Config.load_from_dict({})
        assert config.value is None

    def test_non_bool_strip_strings_rejected_at_class_definition(self) -> None:
        """A non-bool strip_strings would silently change stripping semantics."""
        with pytest.raises(TypeError, match="strip_strings must be a bool"):

            class Bad(DotEnvConfig):
                strip_strings = "true"  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]  # Deliberately invalid: the metaclass rejects a non-bool override.
                name: str = Field()

    def test_non_bool_allow_non_finite_rejected_at_class_definition(self) -> None:
        """A truthy string would otherwise silently enable the policy."""
        with pytest.raises(TypeError, match="allow_non_finite must be a bool"):

            class Bad(DotEnvConfig):
                allow_non_finite = "false"  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]  # Deliberately invalid: the metaclass rejects a non-bool override.
                ratio: float = Field()

    def test_non_bool_allow_non_finite_from_a_mixin_is_rejected(self) -> None:
        """A policy mixin must not bypass the boolean declaration check."""

        class InvalidPolicy:
            allow_non_finite = "false"

        with pytest.raises(TypeError, match="allow_non_finite must be a bool"):

            class Bad(InvalidPolicy, DotEnvConfig):
                ratio: float = Field()


class TestConfigHelperMethods:
    """Test DotEnvConfig helper methods."""

    def test_dict_method_only_includes_set_fields(self) -> None:
        """Test dict() method."""

        class Config(DotEnvConfig):
            field1: str = Field(default="value1")
            field2: str = Field(default="value2")

        config = Config.load_from_dict({})
        config_dict = config.dict()

        assert "field1" in config_dict
        assert "field2" in config_dict
        assert config_dict["field1"] == "value1"

    def test_get_method_with_missing_key(self) -> None:
        """Test get() method with missing key."""

        class Config(DotEnvConfig):
            existing: str = Field(default="value")

        config = Config.load_from_dict({})

        assert config.get("existing") == "value"
        assert config.get("missing") is None
        assert config.get("missing", "default") == "default"

    def test_repr_shows_all_fields(self) -> None:
        """Test __repr__ includes all fields."""

        class Config(DotEnvConfig):
            name: str = Field(default="test")
            port: int = Field(default=8000)

        config = Config.load_from_dict({})
        repr_str = repr(config)

        assert "Config(" in repr_str
        assert "name='test'" in repr_str
        assert "port=8000" in repr_str


class TestLoadValidationToggle:
    """Test load_from_dict validation toggle."""

    def test_load_from_dict_without_validation(self) -> None:
        """Test load_from_dict with validate=False."""

        class Config(DotEnvConfig):
            port: int = Field(ge=1, le=65535)

        # This would normally fail validation
        config = Config.load_from_dict({"PORT": "99999"}, validate=False)

        # Value is coerced but not validated
        assert config.port == 99999

    def test_load_from_dict_validation_default_true(self) -> None:
        """Test that validation is on by default."""

        class Config(DotEnvConfig):
            port: int = Field(ge=1, le=65535)

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"PORT": "99999"})


class TestTypeCoercionEdgeCases:
    """Test edge cases in type coercion."""

    def test_none_value_returns_none(self) -> None:
        """Test that None value returns None (before bool check)."""

        class Config(DotEnvConfig):
            value: str | None = Field()

        config = Config.load_from_dict({"VALUE": ""})
        # Empty string for optional should be None
        assert config.value is None

    def test_unsupported_type_raises_error(self) -> None:
        """Test that unsupported types raise TypeCoercionError."""

        class CustomType:
            pass

        class Config(DotEnvConfig):
            custom: CustomType = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"CUSTOM": "value"})

        assert "Unsupported type" in str(exc_info.value)


class _ModelValidatorInfo:
    """Stand-in for pydantic's model-validator decorator metadata."""

    decorator_repr = "@model_validator"


class _PydanticDescriptorProxy:
    """Stand-in for pydantic's PydanticDescriptorProxy (not a dependency)."""

    def __init__(self) -> None:
        self.decorator_info = _ModelValidatorInfo()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a pydantic decorator proxy is never called")


class _PydanticDataValue:
    """A pydantic-module object without decorator metadata."""

    __module__ = "pydantic.fields"


class _DecoratorInfo:
    """Stand-in for pydantic decorator metadata carrying decorator_repr."""

    def __init__(self, decorator_repr: object) -> None:
        self.decorator_repr = decorator_repr


class _FieldValidatorProxy:
    """Duck-typed @pydantic.field_validator proxy without a pydantic module."""

    def __init__(self) -> None:
        self.decorator_info = _DecoratorInfo("@field_validator")

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a pydantic decorator proxy is never called")


class _PydanticModuleDescriptorProxy:
    """Stand-in for pydantic._internal._decorators.PydanticDescriptorProxy."""

    __module__ = "pydantic._internal._decorators"

    def __init__(self, decorator_info: Any) -> None:
        self.decorator_info = decorator_info

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a pydantic decorator proxy is never called")


class TestPydanticDecoratorGuard:
    """Pydantic validators would silently no-op on DotEnvConfig; reject them.

    Every other class-body value -- including non-validator pydantic
    decorators and pydantic data objects -- is allowed silently.
    """

    def test_model_validator_rejected_at_class_definition(self) -> None:
        with pytest.raises(TypeError) as exc_info:

            class Bad(DotEnvConfig):
                name: str = Field()
                validate_name = _PydanticDescriptorProxy()

        message = str(exc_info.value)
        assert "@pydantic.model_validator is not supported on DotEnvConfig" in message
        assert "post_load()" in message
        assert "dotenvmodel.field_validator" in message

    def test_wrapped_model_validator_rejected_at_class_definition(self) -> None:
        """A staticmethod/classmethod wrapper must not hide the decorator object."""
        with pytest.raises(TypeError, match="post_load"):

            class BadStatic(DotEnvConfig):
                name: str = Field()
                validate_name = staticmethod(_PydanticDescriptorProxy())

        with pytest.raises(TypeError, match="post_load"):

            class BadClass(DotEnvConfig):
                name: str = Field()
                validate_name = classmethod(_PydanticDescriptorProxy())

    def test_pydantic_data_value_allowed_in_class_body(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A pydantic-module data object is not a decorator and must not raise."""

        with (
            warnings.catch_warnings(record=True) as caught,
            caplog.at_level(logging.WARNING),
        ):
            warnings.simplefilter("always")

            class Config(DotEnvConfig):
                name: str = Field()
                pydantic_field = _PydanticDataValue()

        assert caught == []
        assert caplog.records == []
        assert Config.load_from_dict({"NAME": "ada"}).name == "ada"

    def test_non_string_decorator_repr_allowed_at_class_definition(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An unhashable, non-string decorator_repr must not break class creation."""
        odd_proxy = _PydanticModuleDescriptorProxy(_DecoratorInfo(["@model_validator"]))

        with (
            warnings.catch_warnings(record=True) as caught,
            caplog.at_level(logging.WARNING),
        ):
            warnings.simplefilter("always")

            class Config(DotEnvConfig):
                name: str = Field()
                odd = odd_proxy

        assert caught == []
        assert caplog.records == []
        assert Config.load_from_dict({"NAME": "ada"}).name == "ada"

    @pytest.mark.parametrize(
        "variant",
        ["plain", "pydantic_module", "staticmethod", "classmethod"],
    )
    def test_field_validator_rejected_at_class_definition(self, variant: str) -> None:
        """@pydantic.field_validator is rejected and named accurately in the error."""
        decorator_obj: Any
        if variant == "plain":
            decorator_obj = _FieldValidatorProxy()
        elif variant == "pydantic_module":
            decorator_obj = _PydanticModuleDescriptorProxy(_DecoratorInfo("@field_validator"))
        elif variant == "staticmethod":
            decorator_obj = staticmethod(_FieldValidatorProxy())
        else:
            decorator_obj = classmethod(_FieldValidatorProxy())

        with pytest.raises(TypeError) as exc_info:

            class Bad(DotEnvConfig):
                name: str = Field()
                validate_name = decorator_obj

        message = str(exc_info.value)
        assert "@pydantic.field_validator" in message
        assert "@pydantic.model_validator" not in message
        assert "post_load()" in message
        assert "dotenvmodel.field_validator" in message

    @pytest.mark.parametrize(
        "variant",
        ["computed_field_info", "computed_field_descriptor_proxy"],
    )
    def test_computed_field_allowed_at_class_definition(
        self,
        variant: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """@pydantic.computed_field is allowed silently (no TypeError or warning)."""
        computed_field_obj: Any
        if variant == "computed_field_info":
            computed_field_obj = type(
                "ComputedFieldInfo",
                (),
                {"__module__": "pydantic.fields", "decorator_repr": "@computed_field"},
            )()
        else:
            computed_field_obj = _PydanticModuleDescriptorProxy(_DecoratorInfo("@computed_field"))

        with (
            warnings.catch_warnings(record=True) as caught,
            caplog.at_level(logging.WARNING),
        ):
            warnings.simplefilter("always")

            class Config(DotEnvConfig):
                name: str = Field()
                display_name = computed_field_obj

        assert caught == []
        assert caplog.records == []
        assert Config.load_from_dict({"NAME": "ada"}).name == "ada"

    @pytest.mark.parametrize(
        "variant",
        ["field_serializer", "model_serializer", "unrecognised_descriptor"],
    )
    def test_other_pydantic_decorators_allowed_at_class_definition(
        self,
        variant: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Non-validator pydantic decorators are allowed silently (no TypeError or warning)."""
        descriptor_obj: Any
        if variant == "field_serializer":
            descriptor_obj = _PydanticModuleDescriptorProxy(_DecoratorInfo("@field_serializer"))
        elif variant == "model_serializer":
            descriptor_obj = _PydanticModuleDescriptorProxy(_DecoratorInfo("@model_serializer"))
        else:
            descriptor_obj = _PydanticModuleDescriptorProxy(object())

        with (
            warnings.catch_warnings(record=True) as caught,
            caplog.at_level(logging.WARNING),
        ):
            warnings.simplefilter("always")

            class Config(DotEnvConfig):
                name: str = Field()
                serialize_name = descriptor_obj

        assert caught == []
        assert caplog.records == []
        assert Config.load_from_dict({"NAME": "ada"}).name == "ada"


class TestMultiAliasErrorAttribution:
    """Value errors name the matched alias; missing errors keep the primary."""

    def test_type_coercion_error_reports_the_matched_fallback_alias(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(alias=["NEW_PORT", "OLD_PORT"])

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"OLD_PORT": "not-a-number"})

        assert exc_info.value.env_var_name == "OLD_PORT"
        assert "Environment variable: OLD_PORT" in str(exc_info.value)

    def test_constraint_violation_reports_the_matched_fallback_alias(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(ge=1, alias=["NEW_PORT", "OLD_PORT"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"OLD_PORT": "0"})

        assert exc_info.value.env_var_name == "OLD_PORT"
        assert "Hint: Set OLD_PORT" in str(exc_info.value)

    def test_missing_field_reports_the_primary_name_and_lists_fallbacks(self) -> None:
        class Config(DotEnvConfig):
            api_key: str = Field(alias=["NEW_API_KEY", "OLD_API_KEY", "LEGACY_API_KEY"])

        with pytest.raises(MissingFieldError) as exc_info:
            Config.load_from_dict({})

        error = exc_info.value
        assert error.env_var_name == "NEW_API_KEY"
        assert error.fallback_env_var_names == ("OLD_API_KEY", "LEGACY_API_KEY")
        assert "Environment variable name: NEW_API_KEY" in str(error)
        assert "or a fallback alias: OLD_API_KEY, LEGACY_API_KEY" in str(error)

    def test_empty_fallback_keeps_the_primary_name_on_a_missing_field_error(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(alias=["NEW_PORT", "OLD_PORT"])

        with pytest.raises(MissingFieldError) as exc_info:
            Config.load_from_dict({"OLD_PORT": ""})

        error = exc_info.value
        assert error.env_var_name == "NEW_PORT"
        assert error.fallback_env_var_names == ("OLD_PORT",)

    def test_python_field_name_fallback_keeps_the_primary_env_var_on_errors(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(alias=["NEW_PORT", "OLD_PORT"])

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"port": "not-a-number"})

        assert exc_info.value.env_var_name == "NEW_PORT"

    def test_sensitive_field_masks_a_fallback_alias_value(self) -> None:
        class Config(DotEnvConfig):
            secret: SecretStr = Field(min_length=8, alias=["NEW_SECRET", "OLD_SECRET"])

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"OLD_SECRET": "short"})

        error = exc_info.value
        assert error.env_var_name == "OLD_SECRET"
        assert "short" not in str(error)
        assert "**********" in str(error)


class TestUnknownFieldErrorSuggestions:
    """Suggested spellings stay type-checked, values-free, and format cleanly."""

    def test_messages_are_unchanged_without_suggestions(self) -> None:
        error = UnknownFieldError("APP_PROT")

        assert error.suggestions == ()
        assert (
            error.error_msg == "Unknown environment variable: no field in the config tree reads it"
        )
        assert str(error) == (
            "UnknownFieldError: Unknown environment variable 'APP_PROT'.\n\n"
            "Environment variable: APP_PROT\n"
            "Hint: Remove it, add a matching field, list it in extra_ignored_vars or "
            "extra_ignored_prefixes, or set extra_policy='ignore' to allow variables "
            "that no field reads"
        )

    def test_suggestions_render_in_the_summary_and_detail_messages(self) -> None:
        error = UnknownFieldError("APP_PROT", suggestions=("APP_PORT", "APP_POST"))

        assert error.suggestions == ("APP_PORT", "APP_POST")
        assert error.error_msg.endswith(". Did you mean: APP_PORT, APP_POST?")
        assert ("Environment variable: APP_PROT\nDid you mean: APP_PORT, APP_POST?\nHint:") in str(
            error
        )

    def test_suggestions_are_snapshotted_as_a_tuple(self) -> None:
        suggestions = ["APP_PORT"]

        error = UnknownFieldError("APP_PROT", suggestions=suggestions)
        suggestions.append("APP_POST")

        assert error.suggestions == ("APP_PORT",)
        assert "APP_POST" not in error.error_msg
        assert "APP_POST" not in str(error)

    def test_multiple_validation_errors_surface_the_suggestion(self) -> None:
        error = UnknownFieldError("APP_PROT", suggestions=("APP_PORT",))

        message = str(MultipleValidationErrors([error]))

        assert (
            "UnknownFieldError: Unknown environment variable: no field in the config "
            "tree reads it. Did you mean: APP_PORT?"
        ) in message

    @pytest.mark.parametrize(
        "suggestions",
        [
            "APP_PORT",
            b"APP_PORT",
            bytearray(b"APP_PORT"),
        ],
        ids=["str", "bytes", "bytearray"],
    )
    def test_rejects_single_string_or_bytes_suggestions_with_tuple_hint(
        self, suggestions: Any
    ) -> None:
        with pytest.raises(TypeError) as exc_info:
            UnknownFieldError("APP_PROT", suggestions=suggestions)

        message = str(exc_info.value)
        assert f"got a single {type(suggestions).__name__}; wrap it in a tuple" in message
        assert "APP_PORT" not in message

    @pytest.mark.parametrize(
        "suggestions",
        [
            {"APP_PORT"},
            {"APP_PORT": None},
            (name for name in ["APP_PORT"]),
        ],
        ids=["set", "dict", "generator"],
    )
    def test_rejects_non_sequence_suggestions_without_leaking_text(self, suggestions: Any) -> None:
        with pytest.raises(TypeError) as exc_info:
            UnknownFieldError("APP_PROT", suggestions=suggestions)

        assert "APP_PORT" not in str(exc_info.value)
        assert type(suggestions).__name__ in str(exc_info.value)

    def test_rejects_a_non_string_entry_without_leaking_its_value(self) -> None:
        wrong_entries: Any = ("APP_PORT", 9000)

        with pytest.raises(TypeError) as exc_info:
            UnknownFieldError("APP_PROT", suggestions=wrong_entries)

        assert "int" in str(exc_info.value)
        assert "9000" not in str(exc_info.value)
        assert "APP_PORT" not in str(exc_info.value)

    @pytest.mark.parametrize(
        "suggestions",
        [
            ("",),
            ("   ",),
            ("APP_PORT", "\t\n"),
        ],
        ids=["empty", "spaces", "whitespace_after_valid"],
    )
    def test_rejects_blank_suggestion_entries_without_leaking_text(
        self, suggestions: tuple[str, ...]
    ) -> None:
        with pytest.raises(ValueError, match="non-empty strings") as exc_info:
            UnknownFieldError("APP_PROT", suggestions=suggestions)

        message = str(exc_info.value)
        assert "APP_PORT" not in message
        assert "   " not in message
        assert "\\t" not in message
