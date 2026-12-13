"""Tests for JSON type parsing."""

from typing import Any

import pytest

from dotenvmodel import (
    DotEnvConfig,
    Field,
    MissingFieldError,
    MultipleValidationErrors,
    TypeCoercionError,
)
from dotenvmodel.types import Json
from tests.conftest import assert_secret_absent_from_chain


class TestJsonType:
    """Test Json[T] type."""

    def test_json_dict(self) -> None:
        """Test JSON parsing to dict."""

        class Config(DotEnvConfig):
            feature_flags: Json[dict[str, bool]] = Field()

        config = Config.load_from_dict({"FEATURE_FLAGS": '{"new_ui": true, "beta_api": false}'})

        assert isinstance(config.feature_flags, dict)
        assert config.feature_flags == {"new_ui": True, "beta_api": False}

    def test_json_list(self) -> None:
        """Test JSON parsing to list."""

        class Config(DotEnvConfig):
            allowed_roles: Json[list[str]] = Field()

        config = Config.load_from_dict({"ALLOWED_ROLES": '["admin", "user", "guest"]'})

        assert isinstance(config.allowed_roles, list)
        assert config.allowed_roles == ["admin", "user", "guest"]

    def test_json_nested_structure(self) -> None:
        """Test JSON parsing with nested structure."""

        class Config(DotEnvConfig):
            service_config: Json[dict[str, dict[str, str]]] = Field()

        config = Config.load_from_dict(
            {
                "SERVICE_CONFIG": '{"api": {"host": "localhost", "port": "8080"}, "db": {"host": "dbserver"}}'
            }
        )

        assert config.service_config == {
            "api": {"host": "localhost", "port": "8080"},
            "db": {"host": "dbserver"},
        }

    def test_json_numbers(self) -> None:
        """Test JSON parsing with numbers."""

        class Config(DotEnvConfig):
            settings: Json[dict[str, int]] = Field()

        config = Config.load_from_dict({"SETTINGS": '{"timeout": 30, "retries": 3}'})

        assert config.settings == {"timeout": 30, "retries": 3}
        assert isinstance(config.settings["timeout"], int)

    def test_json_mixed_types(self) -> None:
        """Test JSON parsing with mixed types."""

        class Config(DotEnvConfig):
            config: Json[dict] = Field()

        config = Config.load_from_dict(
            {"CONFIG": '{"name": "app", "version": 1, "enabled": true, "tags": ["prod", "stable"]}'}
        )

        assert config.config["name"] == "app"
        assert config.config["version"] == 1
        assert config.config["enabled"] is True
        assert config.config["tags"] == ["prod", "stable"]

    def test_json_empty_object(self) -> None:
        """Test JSON parsing empty object."""

        class Config(DotEnvConfig):
            empty: Json[dict] = Field()

        config = Config.load_from_dict({"EMPTY": "{}"})
        assert config.empty == {}

    def test_json_empty_array(self) -> None:
        """Test JSON parsing empty array."""

        class Config(DotEnvConfig):
            empty: Json[list] = Field()

        config = Config.load_from_dict({"EMPTY": "[]"})
        assert config.empty == []

    def test_json_invalid_syntax(self) -> None:
        """Test JSON parsing with invalid syntax."""

        class Config(DotEnvConfig):
            data: Json[dict] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATA": '{"invalid": json}'})

        assert "Invalid JSON format" in str(exc_info.value)

    def test_json_type_mismatch_dict(self) -> None:
        """Test JSON parsing type mismatch - expected dict, got list."""

        class Config(DotEnvConfig):
            settings: Json[dict] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"SETTINGS": '["not", "a", "dict"]'})

        assert "Expected JSON object (dict)" in str(exc_info.value)

    def test_json_type_mismatch_list(self) -> None:
        """Test JSON parsing type mismatch - expected list, got dict."""

        class Config(DotEnvConfig):
            items: Json[list] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"ITEMS": '{"not": "a list"}'})

        assert "Expected JSON array (list)" in str(exc_info.value)

    def test_json_parameterized_dict_rejects_array(self) -> None:
        """A parameterized Json[dict[...]] enforces the dict shape too."""

        class Config(DotEnvConfig):
            flags: Json[dict[str, bool]] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"FLAGS": '["not", "a", "dict"]'})

        assert "Expected JSON object (dict)" in str(exc_info.value)

    def test_json_parameterized_list_rejects_object(self) -> None:
        """A parameterized Json[list[...]] enforces the list shape too."""

        class Config(DotEnvConfig):
            roles: Json[list[str]] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"ROLES": '{"not": "a list"}'})

        assert "Expected JSON array (list)" in str(exc_info.value)

    def test_json_parameterized_containers_only_validate_root_shape(self) -> None:
        """Parameterized Json containers leave their element values unchecked."""

        class Config(DotEnvConfig):
            settings: Json[dict[str, int]] = Field()
            roles: Json[list[str]] = Field()

        config = Config.load_from_dict({"SETTINGS": '{"timeout": "thirty"}', "ROLES": "[1, true]"})

        assert config.settings == {"timeout": "thirty"}
        assert config.roles == [1, True]

    def test_json_with_default(self) -> None:
        """Test JSON field with default value."""

        class Config(DotEnvConfig):
            options: Json[dict] = Field(default_factory=dict)

        config = Config.load_from_dict({})
        assert config.options == {}

    def test_json_unicode(self) -> None:
        """Test JSON parsing with Unicode characters."""

        class Config(DotEnvConfig):
            labels: Json[dict[str, str]] = Field()

        config = Config.load_from_dict({"LABELS": '{"message": "Hello 世界", "emoji": "🚀"}'})

        assert config.labels["message"] == "Hello 世界"
        assert config.labels["emoji"] == "🚀"

    def test_json_escaped_quotes(self) -> None:
        """Test JSON parsing with escaped quotes."""

        class Config(DotEnvConfig):
            data: Json[dict] = Field()

        config = Config.load_from_dict({"DATA": '{"quote": "He said \\"hello\\""}'})
        assert config.data["quote"] == 'He said "hello"'

    def test_json_null_values(self) -> None:
        """Test JSON parsing with null values."""

        class Config(DotEnvConfig):
            data: Json[dict] = Field()

        config = Config.load_from_dict({"DATA": '{"value": null, "name": "test"}'})
        assert config.data["value"] is None
        assert config.data["name"] == "test"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ('{"nested": {"value": 42}}', {"nested": {"value": 42}}),
            ("[1, 2, 3]", [1, 2, 3]),
            ('"hello"', "hello"),
            ("42", 42),
            ("true", True),
        ],
    )
    def test_json_any_accepts_arbitrary_json_without_shape_validation(
        self, raw: str, expected: Any
    ) -> None:
        """Json[Any] parses any valid JSON value without enforcing dict/list shape."""

        class Config(DotEnvConfig):
            raw_config: Json[Any] = Field()

        config = Config.load_from_dict({"RAW_CONFIG": raw})
        assert config.raw_config == expected

    def test_json_none_inner_type(self) -> None:
        """Json[None] remains a supported scalar annotation."""

        class Config(DotEnvConfig):
            data: Json[None] = Field(default=None)

        config = Config.load_from_dict({"DATA": "null"})
        assert config.data is None

    def test_bare_json_parses_unvalidated_values(self) -> None:
        """Bare Json parses arbitrary JSON payloads without container type checks."""

        class Config(DotEnvConfig):
            raw_config: Json = Field()

        assert Config.load_from_dict({"RAW_CONFIG": '{"nested": {"value": 42}}'}).raw_config == {
            "nested": {"value": 42}
        }
        assert Config.load_from_dict({"RAW_CONFIG": '[1, "two", true]'}).raw_config == [
            1,
            "two",
            True,
        ]
        assert Config.load_from_dict({"RAW_CONFIG": "42"}).raw_config == 42

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"RAW_CONFIG": "{invalid}"})
        err = exc_info.value
        assert "Invalid JSON format" in str(err)
        assert err.value is None
        assert err.field_type is None
        assert err.__cause__ is None
        assert err.__context__ is None

    def test_bare_json_optional_behavior(self) -> None:
        """Optional bare Json yields None on missing/empty and parses non-empty values."""

        class Config(DotEnvConfig):
            raw_config: Json | None = Field()

        assert Config.load_from_dict({}).raw_config is None
        assert Config.load_from_dict({"RAW_CONFIG": ""}).raw_config is None
        assert Config.load_from_dict({"RAW_CONFIG": '{"a": 1}'}).raw_config == {"a": 1}
        assert Config.load_from_dict({"RAW_CONFIG": "42"}).raw_config == 42

    @pytest.mark.parametrize("external_data", [{}, {"RAW_CONFIG": ""}], ids=["missing", "empty"])
    def test_bare_json_required_missing_or_empty_raises(
        self, external_data: dict[str, str]
    ) -> None:
        """Required bare Json raises MissingFieldError when missing or empty."""

        class Config(DotEnvConfig):
            raw_config: Json = Field()

        with pytest.raises(MissingFieldError):
            Config.load_from_dict(external_data)


class TestJsonErrorRedaction:
    """JSON failures report position and shape without echoing the payload."""

    SECRET_PAYLOAD = '{"private_key": "hunter2-json-secret", "note": "leaked"}'

    def test_invalid_json_reports_position_without_the_payload(self) -> None:
        """A decode failure carries only parser metadata and has an empty chain."""

        class Config(DotEnvConfig):
            data: Json[dict[str, bool]] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATA": '{ "private_key": "hunter2-json-secret", }'})

        err = exc_info.value
        assert err.value is None
        assert err.field_type == dict[str, bool]
        assert "Invalid JSON format" in err.error_msg
        assert "line 1" in err.error_msg
        assert "column" in err.error_msg
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2-json-secret", "private_key")

    def test_decode_failure_drops_preexisting_exception_context(self) -> None:
        """Loading during caller error handling must not attach that exception's payload."""

        class Config(DotEnvConfig):
            data: Json[dict] = Field()

        try:
            raise ValueError(self.SECRET_PAYLOAD)
        except ValueError:
            with pytest.raises(TypeCoercionError) as exc_info:
                Config.load_from_dict({"DATA": "{invalid}"})

        err = exc_info.value
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2-json-secret", "private_key")

    def test_aggregated_decode_failure_drops_preexisting_exception_context(self) -> None:
        """Aggregation must not reattach a caller exception beside a safe JSON error."""

        class Config(DotEnvConfig):
            data: Json[dict] = Field()
            required: str = Field()

        try:
            raise ValueError(self.SECRET_PAYLOAD)
        except ValueError:
            with pytest.raises(MultipleValidationErrors) as exc_info:
                Config.load_from_dict({"DATA": "{invalid}"})

        err = exc_info.value
        assert err.__cause__ is None
        assert err.__context__ is None
        assert all(error.__context__ is None for error in err.errors)
        assert_secret_absent_from_chain(err, "hunter2-json-secret", "private_key")

    def test_aggregated_decode_failure_sanitizes_sibling_cause_context(self) -> None:
        """A sibling's explicit cause must not retain the caller's ambient exception."""

        def reject(value: str, ctx: Any) -> str:
            raise ValueError("ordinary validator failure")

        class Config(DotEnvConfig):
            data: Json[dict] = Field()
            plain: str = Field(validator=reject)

        try:
            raise ValueError(self.SECRET_PAYLOAD)
        except ValueError:
            with pytest.raises(MultipleValidationErrors) as exc_info:
                Config.load_from_dict({"DATA": "{invalid}", "PLAIN": "value"})

        sibling = next(error for error in exc_info.value.errors if error.field_name == "plain")
        assert isinstance(sibling.__cause__, ValueError)
        assert str(sibling.__cause__) == "ordinary validator failure"
        assert_secret_absent_from_chain(sibling, "hunter2-json-secret", "private_key")

    @pytest.mark.parametrize(
        ("field_type", "raw", "expected_field_type", "expected_locators", "expected_detail"),
        [
            pytest.param(
                list[Json[dict]],
                '{"ok": true}|{"private_key": "hunter2-json-secret",}',
                list,
                ("list element at index 1",),
                "Invalid JSON format",
                id="list",
            ),
            pytest.param(
                tuple[Json[dict], ...],
                '{"ok": true}|{"private_key": "hunter2-json-secret",}',
                tuple,
                ("tuple element at index 1",),
                "Invalid JSON format",
                id="tuple",
            ),
            pytest.param(
                set[Json[int]],
                '1|{"private_key": "hunter2-json-secret",}',
                set,
                ("set element at index 1",),
                "Invalid JSON format",
                id="set",
            ),
            pytest.param(
                dict[str, Json[dict]],
                'first={"ok": true}|secret_entry={"private_key": "hunter2-json-secret",}',
                dict,
                ("dict value at entry 1",),
                "Invalid JSON format",
                id="dict-value",
            ),
            pytest.param(
                dict[Json[str], str],
                '"ok"=1|{"private_key": "hunter2-json-secret",}=2',
                dict,
                ("dict key at entry 1",),
                "Invalid JSON format",
                id="dict-key",
            ),
            pytest.param(
                list[list[Json[dict]]],
                '{"ok": true}|{"private_key": "hunter2-json-secret",}',
                list,
                ("list element at index 1", "list element at index 0"),
                "Invalid JSON format",
                id="nested-list",
            ),
            pytest.param(
                list[Json[dict]],
                '{"ok": true}|["hunter2-json-secret"]',
                list,
                ("list element at index 1",),
                "Expected JSON object (dict)",
                id="list-shape-mismatch",
            ),
        ],
    )
    def test_collection_decode_failure_does_not_reattach_the_payload(
        self,
        field_type: Any,
        raw: str,
        expected_field_type: type,
        expected_locators: tuple[str, ...],
        expected_detail: str,
    ) -> None:
        """Collection wrappers preserve container type and safe locators without the payload."""
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {"__annotations__": {"data": field_type}, "data": Field(separator="|")},
        )

        try:
            raise ValueError(self.SECRET_PAYLOAD)
        except ValueError:
            with pytest.raises(TypeCoercionError) as exc_info:
                config_cls.load_from_dict({"DATA": raw})

        err = exc_info.value
        assert err.value is None
        assert err.field_type is expected_field_type
        for locator in expected_locators:
            assert locator in err.error_msg
        assert expected_detail in err.error_msg
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(
            err, "hunter2-json-secret", "private_key", "secret_entry", '{"private_key"'
        )

    def test_default_decode_failure_drops_preexisting_exception_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Template-default reconstruction must not retain the caller's exception."""
        monkeypatch.setenv("JSON_VALUE", "{invalid}")

        class Config(DotEnvConfig):
            data: Json[dict] = Field(default="${JSON_VALUE}")

        try:
            raise ValueError(self.SECRET_PAYLOAD)
        except ValueError:
            with pytest.raises(TypeCoercionError) as exc_info:
                Config.load_from_dict({})

        err = exc_info.value
        assert err.value == "${JSON_VALUE}"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2-json-secret", "private_key")

    def test_root_shape_mismatch_reports_expected_type_without_the_payload(self) -> None:
        """A valid-but-wrong root container is value-free and names the declared shape."""

        class Config(DotEnvConfig):
            items: Json[list[str]] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"ITEMS": self.SECRET_PAYLOAD})

        err = exc_info.value
        assert err.value is None
        assert err.field_type == list[str]
        assert "Expected JSON array (list)" in err.error_msg
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2-json-secret", "private_key")

    def test_sensitive_json_field_keeps_generic_coercion_mask(self) -> None:
        """``Field(sensitive=True)`` still replaces the JSON diagnostic wholesale."""

        class Config(DotEnvConfig):
            data: Json[dict] = Field(sensitive=True)

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATA": "{invalid}"})

        err = exc_info.value
        assert err.error_msg == "value was redacted because the field is sensitive"
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "{invalid}")

    def test_sensitive_decode_failure_drops_preexisting_exception_context(self) -> None:
        """The generic sensitive-field wrapper also drops the caller's active exception."""

        class Config(DotEnvConfig):
            data: Json[dict] = Field(sensitive=True)

        try:
            raise ValueError(self.SECRET_PAYLOAD)
        except ValueError:
            with pytest.raises(TypeCoercionError) as exc_info:
                Config.load_from_dict({"DATA": "{invalid}"})

        err = exc_info.value
        assert err.error_msg == "value was redacted because the field is sensitive"
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2-json-secret", "private_key")


class TestJsonEmptyValue:
    """An empty external value fills a JSON container shape instead of None."""

    def test_json_list_empty_value_is_empty_list(self) -> None:
        """Json[list] keeps its declared list shape when the value is empty."""

        class Config(DotEnvConfig):
            allowed_roles: Json[list[str]] = Field()

        config = Config.load_from_dict({"ALLOWED_ROLES": ""})
        assert config.allowed_roles == []
        assert isinstance(config.allowed_roles, list)

    def test_json_dict_empty_value_is_empty_dict(self) -> None:
        """Json[dict] keeps its declared dict shape when the value is empty."""

        class Config(DotEnvConfig):
            feature_flags: Json[dict[str, bool]] = Field()

        config = Config.load_from_dict({"FEATURE_FLAGS": ""})
        assert config.feature_flags == {}
        assert isinstance(config.feature_flags, dict)

    def test_empty_value_does_not_invoke_default_factory(self) -> None:
        """An empty JSON collection comes from the value, never the factory."""
        factory_calls: list[str] = []

        def factory() -> list[str]:
            factory_calls.append("called")
            return ["from-factory"]

        class Config(DotEnvConfig):
            allowed_roles: Json[list[str]] = Field(default_factory=factory)

        config = Config.load_from_dict({"ALLOWED_ROLES": ""})
        assert config.allowed_roles == []
        assert factory_calls == []

    def test_scalar_json_empty_value_uses_default(self) -> None:
        """A scalar Json[T] has no container shape, so it falls back to its default."""

        class Config(DotEnvConfig):
            retries: Json[int] = Field(default=3)

        config = Config.load_from_dict({"RETRIES": ""})
        assert config.retries == 3

    def test_bare_json_empty_value_uses_default(self) -> None:
        """Bare Json has no container shape, so an empty value resolves its default."""

        class Config(DotEnvConfig):
            raw_config: Json = Field(default='{"fallback": true}')

        config = Config.load_from_dict({"RAW_CONFIG": ""})
        assert config.raw_config == {"fallback": True}


class TestJsonWhitespaceOnlyValue:
    """A whitespace-only external value is unset for bare and scalar Json, like ""."""

    @pytest.mark.parametrize("strip_strings", [False, True], ids=["default_strip", "class_strip"])
    @pytest.mark.parametrize("raw", ["   ", "\t\n"], ids=["spaces", "tabs_newline"])
    def test_scalar_json_whitespace_value_uses_default(self, raw: str, strip_strings: bool) -> None:
        """Bare Json, Json[Any] and scalar Json[T] have no shape to fill and fall back."""
        strip_default = strip_strings

        class Config(DotEnvConfig):
            strip_strings = strip_default

            retries: Json[int] = Field(default=3)
            settings: Json[Any] = Field(default={"fallback": True})
            raw_config: Json = Field(default='{"fallback": true}')

        config = Config.load_from_dict({"RETRIES": raw, "SETTINGS": raw, "RAW_CONFIG": raw})

        assert config.retries == 3
        assert config.settings == {"fallback": True}
        assert config.raw_config == {"fallback": True}

    @pytest.mark.parametrize("raw", ["   ", "\t\n"], ids=["spaces", "tabs_newline"])
    def test_optional_scalar_json_whitespace_value_is_none(self, raw: str) -> None:
        """Optional bare, Any, and scalar Json forms resolve whitespace to None."""

        class Config(DotEnvConfig):
            raw_config: Json | None = Field()
            settings: Json[Any] | None = Field()
            retries: Json[int] | None = Field()

        config = Config.load_from_dict({"RAW_CONFIG": raw, "SETTINGS": raw, "RETRIES": raw})

        assert config.raw_config is None
        assert config.settings is None
        assert config.retries is None

    @pytest.mark.parametrize("raw", ["   ", "\t\n"], ids=["spaces", "tabs_newline"])
    def test_required_bare_json_whitespace_value_is_missing(self, raw: str) -> None:
        """A required bare Json treats a whitespace-only value as missing."""

        class Config(DotEnvConfig):
            raw_config: Json = Field()

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"RAW_CONFIG": raw})

    @pytest.mark.parametrize("raw", ["   ", "\t\n"], ids=["spaces", "tabs_newline"])
    def test_container_json_whitespace_value_is_rejected(self, raw: str) -> None:
        """Container Json shapes keep their declared shape and reject blanks as invalid JSON."""

        class ListConfig(DotEnvConfig):
            allowed_roles: Json[list[str]] = Field()

        class DictConfig(DotEnvConfig):
            feature_flags: Json[dict[str, bool]] = Field()

        class BareListConfig(DotEnvConfig):
            allowed_roles: Json[list] = Field()

        class BareDictConfig(DotEnvConfig):
            feature_flags: Json[dict] = Field()

        with pytest.raises(TypeCoercionError):
            ListConfig.load_from_dict({"ALLOWED_ROLES": raw})
        with pytest.raises(TypeCoercionError):
            DictConfig.load_from_dict({"FEATURE_FLAGS": raw})
        with pytest.raises(TypeCoercionError):
            BareListConfig.load_from_dict({"ALLOWED_ROLES": raw})
        with pytest.raises(TypeCoercionError):
            BareDictConfig.load_from_dict({"FEATURE_FLAGS": raw})

    @pytest.mark.parametrize("raw", ["   ", "\t\n"], ids=["spaces", "tabs_newline"])
    def test_optional_container_json_whitespace_value_is_rejected(self, raw: str) -> None:
        """Optional container Json retains its invalid-JSON failure instead of becoming None."""

        class ListConfig(DotEnvConfig):
            allowed_roles: Json[list[str]] | None = Field()

        class DictConfig(DotEnvConfig):
            feature_flags: Json[dict[str, bool]] | None = Field()

        with pytest.raises(TypeCoercionError):
            ListConfig.load_from_dict({"ALLOWED_ROLES": raw})
        with pytest.raises(TypeCoercionError):
            DictConfig.load_from_dict({"FEATURE_FLAGS": raw})
