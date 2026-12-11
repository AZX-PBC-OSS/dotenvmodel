"""Tests for Json type, Optional types, and Literal types."""

import typing
from enum import Enum, IntEnum, StrEnum
from typing import Literal

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    MissingFieldError,
    PostgresDsn,
    RedisDsn,
    Required,
    TypeCoercionError,
)
from dotenvmodel.types import Json

type MultiOpt = PostgresDsn | RedisDsn | None


class TestJsonType:
    """Test Json[T] type."""

    def test_json_dict(self) -> None:
        """Test Json[dict] parsing."""

        class Config(DotEnvConfig):
            feature_flags: Json[dict[str, bool]] = Field()

        config = Config.load_from_dict({"FEATURE_FLAGS": '{"new_ui": true, "beta_api": false}'})
        assert config.feature_flags == {"new_ui": True, "beta_api": False}
        assert isinstance(config.feature_flags, dict)

    def test_json_list(self) -> None:
        """Test Json[list] parsing."""

        class Config(DotEnvConfig):
            allowed_roles: Json[list[str]] = Field()

        config = Config.load_from_dict({"ALLOWED_ROLES": '["admin", "user", "guest"]'})
        assert config.allowed_roles == ["admin", "user", "guest"]
        assert isinstance(config.allowed_roles, list)

    def test_json_nested_structure(self) -> None:
        """Test Json with nested structure."""

        class Config(DotEnvConfig):
            service_config: Json[dict[str, dict[str, str]]] = Field()

        config = Config.load_from_dict(
            {"SERVICE_CONFIG": '{"db": {"host": "localhost", "port": "5432"}}'}
        )
        assert config.service_config == {"db": {"host": "localhost", "port": "5432"}}

    def test_json_invalid_format(self) -> None:
        """Test Json with invalid JSON."""

        class Config(DotEnvConfig):
            data: Json[dict] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DATA": "not valid json"})

        assert "Invalid JSON format" in str(exc_info.value)

    def test_json_type_mismatch_dict(self) -> None:
        """Test Json type mismatch - expected dict, got list."""

        class Config(DotEnvConfig):
            config: Json[dict] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"CONFIG": "[1, 2, 3]"})

        assert "Expected JSON object (dict)" in str(exc_info.value)

    def test_json_type_mismatch_list(self) -> None:
        """Test Json type mismatch - expected list, got dict."""

        class Config(DotEnvConfig):
            items: Json[list] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"ITEMS": '{"key": "value"}'})

        assert "Expected JSON array (list)" in str(exc_info.value)


class TestOptionalTypes:
    """Test Optional type handling."""

    def test_optional_str_with_value(self) -> None:
        """Test optional string with value."""

        class Config(DotEnvConfig):
            name: str | None = Field()

        config = Config.load_from_dict({"NAME": "test"})
        assert config.name == "test"

    def test_optional_str_without_value(self) -> None:
        """Test optional string without value (auto None)."""

        class Config(DotEnvConfig):
            name: str | None = Field()

        config = Config.load_from_dict({})
        assert config.name is None

    def test_optional_int(self) -> None:
        """Test optional int."""

        class Config(DotEnvConfig):
            port: int | None = Field()

        # With value
        config = Config.load_from_dict({"PORT": "8000"})
        assert config.port == 8000

        # Without value
        config = Config.load_from_dict({})
        assert config.port is None

    def test_optional_using_typing_optional(self) -> None:
        """Test Optional using typing.Optional."""

        class Config(DotEnvConfig):
            value: str | None = Field()

        config = Config.load_from_dict({})
        assert config.value is None

    def test_optional_with_explicit_default(self) -> None:
        """Test Optional with explicit default value."""

        class Config(DotEnvConfig):
            name: str | None = Field(default="default-name")

        config = Config.load_from_dict({})
        assert config.name == "default-name"

    @pytest.mark.parametrize(
        "build_marker",
        [
            pytest.param(lambda: Field(...), id="field-ellipsis"),
            pytest.param(lambda: Required, id="required-sentinel"),
            pytest.param(lambda: ..., id="bare-ellipsis"),
        ],
    )
    def test_explicit_required_markers_keep_optional_scalars_required(
        self, build_marker: typing.Callable[[], typing.Any]
    ) -> None:
        """Field(...), Required, and bare ... keep Optional[T] / T | None required."""

        class Config(DotEnvConfig):
            pipe_int: int | None = build_marker()
            typing_int: typing.Optional[int] = build_marker()  # noqa: UP045  # Explicitly testing legacy Optional spelling.
            implicit_none: int | None = Field()

        fields = Config.get_fields()
        assert fields["pipe_int"][1].required is True
        assert fields["typing_int"][1].required is True
        assert fields["implicit_none"][1].required is False

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"TYPING_INT": "7"})

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"PIPE_INT": "7"})

        config = Config.load_from_dict({"PIPE_INT": "7", "TYPING_INT": "9"})
        assert config.pipe_int == 7
        assert config.typing_int == 9
        assert config.implicit_none is None

    @pytest.mark.parametrize(
        "build_marker",
        [
            pytest.param(lambda: Field(...), id="field-ellipsis"),
            pytest.param(lambda: Required, id="required-sentinel"),
            pytest.param(lambda: ..., id="bare-ellipsis"),
        ],
    )
    def test_explicit_required_optional_fields_reject_blank_values(
        self, build_marker: typing.Callable[[], typing.Any]
    ) -> None:
        """Explicitly required Optional fields reject blank values instead of resolving None."""

        class Mode(Enum):
            LIVE = "live"
            BATCH = "batch"

        class Config(DotEnvConfig):
            req_int: int | None = build_marker()
            req_enum: Mode | None = build_marker()
            req_literal: Literal["live", "batch"] | None = build_marker()
            opt_int: int | None = Field()
            opt_enum: Mode | None = Field()
            opt_literal: Literal["live", "batch"] | None = Field()

        valid = {"REQ_INT": "42", "REQ_ENUM": "live", "REQ_LITERAL": "batch"}

        # Empty values map to None for Field() Optionals, never for explicitly required ones.
        loaded = Config.load_from_dict({**valid, "OPT_INT": "", "OPT_ENUM": "", "OPT_LITERAL": ""})
        assert loaded.opt_int is None
        assert loaded.opt_enum is None
        assert loaded.opt_literal is None

        # Non-string scalar whitespace normalizes to empty -> None on Field(), MissingFieldError on required.
        assert Config.load_from_dict({**valid, "OPT_INT": "   "}).opt_int is None

        for key in ("REQ_INT", "REQ_ENUM", "REQ_LITERAL"):
            with pytest.raises(MissingFieldError):
                Config.load_from_dict({**valid, key: ""})

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({**valid, "REQ_INT": "   "})

        # Unmatched whitespace on Optional Enum/Literal raises TypeCoercionError whether required or not.
        for key in ("REQ_ENUM", "REQ_LITERAL", "OPT_ENUM", "OPT_LITERAL"):
            with pytest.raises(TypeCoercionError):
                Config.load_from_dict({**valid, key: "   "})

    def test_field_ellipsis_with_constraints_keeps_optional_required(self) -> None:
        """Field(..., ge=1) on an Optional annotation stays required and validates."""

        class Config(DotEnvConfig):
            port: int | None = Field(..., ge=1, le=65535)

        assert Config.get_fields()["port"][1].required is True

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({})

        assert Config.load_from_dict({"PORT": "8080"}).port == 8080

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"PORT": "0"})

    def test_optional_empty_string(self) -> None:
        """Test optional field with empty string."""

        class Config(DotEnvConfig):
            value: str | None = Field()

        config = Config.load_from_dict({"VALUE": ""})
        assert config.value is None

    def test_optional_list(self) -> None:
        """Test optional list."""

        class Config(DotEnvConfig):
            items: list[str] | None = Field()

        # With value
        config = Config.load_from_dict({"ITEMS": "a,b,c"})
        assert config.items == ["a", "b", "c"]

        # Without value
        config = Config.load_from_dict({})
        assert config.items is None

    def test_optional_with_validation(self) -> None:
        """Test Optional field with validation constraints."""

        class Config(DotEnvConfig):
            port: int | None = Field(ge=1, le=65535)

        # Valid value
        config = Config.load_from_dict({"PORT": "8000"})
        assert config.port == 8000

        # None is valid
        config = Config.load_from_dict({})
        assert config.port is None

        # Invalid value still raises
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"PORT": "99999"})

    def test_multi_member_union_with_none_defaults_to_none(self) -> None:
        """Multi-member unions including None remain optional with implicit None default."""

        class Config(DotEnvConfig):
            dsn: PostgresDsn | RedisDsn | None = Field()
            aliased_dsn: MultiOpt = Field()

        fields = Config.get_fields()
        assert fields["dsn"][1].required is False
        assert fields["aliased_dsn"][1].required is False

        config = Config.load_from_dict({})
        assert config.dsn is None
        assert config.aliased_dsn is None

    def test_callable_returning_none_is_not_implicitly_optional(self) -> None:
        """Non-union generics containing NoneType (like typing.Callable) stay required."""

        class Config(DotEnvConfig):
            handler: typing.Callable[[str], None] = Field()

        assert Config.get_fields()["handler"][1].required is True


class TestLiteralType:
    """Test Literal type handling."""

    def test_literal_string(self) -> None:
        """Test Literal with string values."""

        class Config(DotEnvConfig):
            environment: Literal["dev", "test", "staging", "prod"] = Field()

        config = Config.load_from_dict({"ENVIRONMENT": "prod"})
        assert config.environment == "prod"

    def test_literal_invalid_value(self) -> None:
        """Test Literal with invalid value."""

        class Config(DotEnvConfig):
            env: Literal["dev", "test", "prod"] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"ENV": "staging"})

        assert "must be one of" in str(exc_info.value).lower()

    def test_literal_with_default(self) -> None:
        """Test Literal with default value."""

        class Config(DotEnvConfig):
            log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(default="INFO")

        config = Config.load_from_dict({})
        assert config.log_level == "INFO"

    def test_literal_required_field_missing(self) -> None:
        """Test Literal field that is required and missing."""

        class Config(DotEnvConfig):
            mode: Literal["fast", "slow"] = Field()

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({})

    def test_literal_empty_string_accepted_when_member(self) -> None:
        """Literal accepts an empty value when '' is an allowed member (even with a default)."""

        class Config(DotEnvConfig):
            prefix: Literal["", "v1", "v2"] = Field(default="v1")

        config = Config.load_from_dict({"PREFIX": ""})
        assert config.prefix == ""

    def test_literal_empty_string_uses_default_when_not_a_member(self) -> None:
        """A blank value matching no member is unset, so the Literal default applies."""

        class Config(DotEnvConfig):
            mode: Literal["fast", "slow"] = Field(default="fast")

        assert Config.load_from_dict({"MODE": ""}).mode == "fast"

    def test_literal_empty_string_rejected_when_required(self) -> None:
        """A required Literal keeps rejecting an empty value that matches no member."""

        class Config(DotEnvConfig):
            mode: Literal["fast", "slow"] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"MODE": ""})

        assert "must be one of" in str(exc_info.value).lower()

    def test_literal_whitespace_only_uses_default_when_not_a_member(self) -> None:
        """Whitespace-only input matching no member is unset, so the default applies."""

        class Config(DotEnvConfig):
            mode: Literal["fast", "slow"] = Field(default="fast")

        assert Config.load_from_dict({"MODE": "   "}).mode == "fast"

    def test_literal_whitespace_only_rejected_when_required(self) -> None:
        """A required Literal keeps rejecting whitespace-only input."""

        class Config(DotEnvConfig):
            mode: Literal["fast", "slow"] = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"MODE": "   "})

        assert "must be one of" in str(exc_info.value).lower()

    @pytest.mark.parametrize("raw", ["", "   "], ids=["empty", "whitespace_only"])
    def test_literal_non_string_default_applies_to_blank_value(self, raw: str) -> None:
        """A blank value resolves the bool default instead of selecting False."""

        class Config(DotEnvConfig):
            debug: Literal[True, False] = Field(default=True)

        assert Config.load_from_dict({"DEBUG": raw}).debug is True

    def test_literal_whitespace_only_accepted_when_member(self) -> None:
        """Literal keeps its member semantics for a whitespace-only allowed value."""

        class Config(DotEnvConfig):
            mode: Literal["   ", "fast"] = Field(default="fast")

        assert Config.load_from_dict({"MODE": "   "}).mode == "   "

    def test_optional_literal_empty_string_is_none_even_with_a_default(self) -> None:
        """An Optional Literal keeps empty -> None; its default stays inert."""

        class Config(DotEnvConfig):
            mode: Literal["fast", "slow"] | None = Field(default="fast")

        assert Config.load_from_dict({"MODE": ""}).mode is None

    def test_optional_literal_whitespace_only_value_raises(self) -> None:
        """An Optional Literal keeps rejecting whitespace-only input."""

        class Config(DotEnvConfig):
            mode: Literal["fast", "slow"] | None = Field(default="fast")

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"MODE": "   "})

    def test_literal_non_string_members_coerce(self) -> None:
        """int, bool, Enum, bytes, and None members all coerce from their external spelling."""

        class Region(StrEnum):
            US = "us"
            EU = "eu"

        class Priority(IntEnum):
            LOW = 1
            HIGH = 2

        class Config(DotEnvConfig):
            replicas: Literal[2, 3] = Field()
            debug: Literal[True, False] = Field()
            region: Literal[Region.US, Region.EU] = Field()
            priority: Literal[Priority.LOW, Priority.HIGH] = Field()
            marker: Literal[b"x"] = Field()
            fallback: Literal[None, "a"] = Field()

        config = Config.load_from_dict(
            {
                "REPLICAS": "3",
                "DEBUG": "true",
                "REGION": "us",
                "PRIORITY": "2",
                "MARKER": "x",
                "FALLBACK": "a",
            }
        )

        assert config.replicas == 3
        assert type(config.replicas) is int
        assert config.debug is True
        assert config.region is Region.US
        assert config.priority is Priority.HIGH
        assert config.marker == b"x"
        assert config.fallback == "a"

    def test_literal_inside_a_collection_coerces_each_item(self) -> None:
        """A collection of a non-string Literal coerces every separated item."""

        class Config(DotEnvConfig):
            ports: list[Literal[80, 443]] = Field(default_factory=list)

        assert Config.load_from_dict({"PORTS": "80,443,80"}).ports == [80, 443, 80]


class TestEmptyStringHandling:
    """Test empty string handling for various types."""

    def test_empty_string_to_none_for_int(self) -> None:
        """Test empty string converts to None for int."""

        class Config(DotEnvConfig):
            value: int | None = Field()

        config = Config.load_from_dict({"VALUE": ""})
        assert config.value is None

    def test_empty_string_for_required_bool_fails(self) -> None:
        """An empty external value is unset, so a required bool is missing."""

        class Config(DotEnvConfig):
            flag: bool = Field()

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"FLAG": ""})

    def test_empty_string_for_required_int_fails(self) -> None:
        """Test empty string for required int field fails."""

        class Config(DotEnvConfig):
            count: int = Field()

        # Empty string should result in None, which fails validation for required field
        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"COUNT": ""})

    def test_empty_string_for_list(self) -> None:
        """Test empty string returns empty list."""

        class Config(DotEnvConfig):
            items: list[str] = Field()

        config = Config.load_from_dict({"ITEMS": ""})
        assert config.items == []

    def test_empty_string_for_dict(self) -> None:
        """Test empty string returns empty dict."""

        class Config(DotEnvConfig):
            headers: dict[str, str] = Field()

        config = Config.load_from_dict({"HEADERS": ""})
        assert config.headers == {}

    def test_empty_string_for_set(self) -> None:
        """Test empty string returns empty set."""

        class Config(DotEnvConfig):
            tags: set[str] = Field()

        config = Config.load_from_dict({"TAGS": ""})
        assert config.tags == set()


class TestCollectionValidation:
    """Test collection size validation (min_items, max_items)."""

    def test_list_min_items(self) -> None:
        """Test list min_items validation."""

        class Config(DotEnvConfig):
            allowed_ips: list[str] = Field(min_items=1)

        assert len(Config.load_from_dict({"ALLOWED_IPS": "192.168.1.1,10.0.0.1"}).allowed_ips) == 2

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"ALLOWED_IPS": ""})

    def test_list_max_items(self) -> None:
        """Test list max_items validation."""

        class Config(DotEnvConfig):
            backup_servers: list[str] = Field(max_items=3)

        config = Config.load_from_dict({"BACKUP_SERVERS": "server1,server2,server3"})
        assert len(config.backup_servers) == 3

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"BACKUP_SERVERS": "server1,server2,server3,server4"})
