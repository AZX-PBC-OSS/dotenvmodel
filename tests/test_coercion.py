"""Tests for type coercion logic."""

import typing
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum, IntEnum, IntFlag, StrEnum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal, cast
from uuid import UUID

import pytest
from typing_extensions import TypeForm

from dotenvmodel import DotEnvConfig, Field, TypeCoercionError
from dotenvmodel.coercion import (
    _coerce_bool,
    _coerce_dict,
    _coerce_generic,
    _coerce_list,
    _coerce_literal,
    _coerce_set,
    _coerce_tuple,
    _rebase_relative_path,
    apply_strip,
    coerce_value,
    contains_path_type,
)
from dotenvmodel.types import HttpUrl, Json, PostgresDsn, RedisDsn, SecretStr
from tests.conftest import assert_secret_absent_from_chain


def _type_form(tp: object) -> TypeForm[Any]:
    """Assert a runtime annotation pyright's provisional ``TypeForm`` support rejects.

    pyright reports a non-string ``Literal[...]`` expression as its members'
    ``UnionType``; at runtime it is a valid annotation whose origin is
    ``Literal``, which is exactly what these tests exercise.
    """
    return cast("TypeForm[Any]", tp)


class _Priority(IntEnum):
    LOW = 1
    HIGH = 2


class TestCoerceValue:
    """Tests for the main coerce_value function."""

    def test_coerce_none_value_returns_none(self) -> None:
        """Test that None value returns None for non-collection types."""
        result = coerce_value("test_field", None, str, "TEST_FIELD")
        assert result is None

    def test_coerce_empty_string_to_none_for_int(self) -> None:
        """Test that empty string becomes None for int type."""
        result = coerce_value("test_field", "", int, "TEST_FIELD")
        assert result is None

    def test_coerce_empty_string_to_none_for_float(self) -> None:
        """Test that empty string becomes None for float type."""
        result = coerce_value("test_field", "", float, "TEST_FIELD")
        assert result is None

    def test_coerce_whitespace_only_string_is_not_unset(self) -> None:
        """Direct coercion keeps whitespace as content; the unset path is load-time only."""
        with pytest.raises(TypeCoercionError):
            coerce_value("test_field", "   ", int, "TEST_FIELD")

        assert coerce_value("test_field", "   ", str, "TEST_FIELD") == "   "

    def test_coerce_enum_blank_value_raises(self) -> None:
        """Direct Enum coercion keeps rejecting blank values; defaults are load-time only."""
        with pytest.raises(TypeCoercionError, match="Value cannot be None or empty"):
            coerce_value("test_field", "", _Priority, "TEST_FIELD")

        with pytest.raises(TypeCoercionError, match="Value cannot be None or empty"):
            coerce_value("test_field", None, _Priority, "TEST_FIELD")

        with pytest.raises(TypeCoercionError, match="Invalid _Priority value"):
            coerce_value("test_field", "   ", _Priority, "TEST_FIELD")

    def test_coerce_enum_matches_a_member_whose_value_is_empty(self) -> None:
        """A declared empty member wins over the blank-value rejection."""

        class Prefix(Enum):
            NONE = ""
            V1 = "v1"

        assert coerce_value("test_field", "", Prefix, "TEST_FIELD") is Prefix.NONE

    # pyright mistypes the Json[...] alias expressions as GenericAlias, which
    # its provisional TypeForm support rejects — the casts assert the runtime type.
    @pytest.mark.parametrize(
        ("field_type", "expected"),
        [
            pytest.param(cast("TypeForm[Any]", Json[list]), [], id="json-list"),
            pytest.param(cast("TypeForm[Any]", Json[list[str]]), [], id="json-list-of-str"),
            pytest.param(cast("TypeForm[Any]", Json[dict]), {}, id="json-dict"),
            pytest.param(
                cast("TypeForm[Any]", Json[dict[str, int]]), {}, id="json-dict-of-str-int"
            ),
        ],
    )
    def test_coerce_empty_string_to_empty_json_container(
        self, field_type: TypeForm[Any], expected: object
    ) -> None:
        """An empty value fills a JSON container shape, matching the collection types."""
        result = coerce_value("test_field", "", field_type, "TEST_FIELD")
        assert result == expected
        assert type(result) is type(expected)

    def test_coerce_empty_string_to_none_for_scalar_json(self) -> None:
        """A scalar Json[T] has no container shape: empty still coerces to None."""
        result = coerce_value("test_field", "", cast("TypeForm[Any]", Json[int]), "TEST_FIELD")
        assert result is None

    def test_coerce_string_type(self) -> None:
        """Test coercing to string type."""
        result = coerce_value("test_field", "hello", str, "TEST_FIELD")
        assert result == "hello"

    def test_coerce_int_type(self) -> None:
        """Test coercing to int type."""
        result = coerce_value("test_field", "123", int, "TEST_FIELD")
        assert result == 123
        assert isinstance(result, int)

    def test_coerce_int_type_invalid(self) -> None:
        """Test coercing invalid int raises error."""
        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("test_field", "not_a_number", int, "TEST_FIELD")
        assert "TEST_FIELD" in str(exc_info.value)

    def test_coerce_float_type(self) -> None:
        """Test coercing to float type."""
        result = coerce_value("test_field", "123.45", float, "TEST_FIELD")
        assert result == 123.45
        assert isinstance(result, float)

    def test_coerce_float_type_invalid(self) -> None:
        """Test coercing invalid float raises error."""
        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("test_field", "not_a_float", float, "TEST_FIELD")
        assert "TEST_FIELD" in str(exc_info.value)

    def test_coerce_bool_true(self) -> None:
        """Test coercing to bool True."""
        for value in ["true", "1", "yes", "on", "t", "y", "TRUE", "YES"]:
            result = coerce_value("test_field", value, bool, "TEST_FIELD")
            assert result is True

    def test_coerce_bool_false(self) -> None:
        """Test coercing to bool False."""
        for value in ["false", "0", "no", "off", "f", "n", "", "FALSE", "NO"]:
            result = coerce_value("test_field", value, bool, "TEST_FIELD")
            assert result is False

    def test_coerce_path_type(self) -> None:
        """Test coercing to Path type."""
        result = coerce_value("test_field", "/tmp/test", Path, "TEST_FIELD")
        assert result == Path("/tmp/test")
        assert isinstance(result, Path)

    def test_coerce_uuid_type(self) -> None:
        """Test coercing to UUID type."""
        uuid_str = "550e8400-e29b-41d4-a716-446655440000"
        result = coerce_value("test_field", uuid_str, UUID, "TEST_FIELD")
        assert isinstance(result, UUID)
        assert str(result) == uuid_str

    def test_coerce_decimal_type(self) -> None:
        """Test coercing to Decimal type."""
        result = coerce_value("test_field", "123.45", Decimal, "TEST_FIELD")
        assert isinstance(result, Decimal)
        assert result == Decimal("123.45")

    def test_coerce_datetime_type(self) -> None:
        """Test coercing to datetime type."""
        result = coerce_value("test_field", "2024-01-15T10:30:00", datetime, "TEST_FIELD")
        assert isinstance(result, datetime)

    def test_coerce_date_type(self) -> None:
        """Test coercing to date type."""
        result = coerce_value("test_field", "2024-01-15", date, "TEST_FIELD")
        assert result == date(2024, 1, 15)
        assert type(result) is date

    def test_coerce_date_rejects_a_timestamp(self) -> None:
        """A timestamp is not a calendar date: the date branch owns only dates."""
        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("test_field", "2024-01-15T10:30:00", date, "TEST_FIELD")
        assert "Invalid date format" in str(exc_info.value)

    def test_coerce_timedelta_type(self) -> None:
        """Test coercing to timedelta type."""
        result = coerce_value("test_field", "3600", timedelta, "TEST_FIELD")
        assert isinstance(result, timedelta)
        assert result.total_seconds() == 3600

    def test_coerce_timedelta_overflow_is_type_coercion_error(self) -> None:
        """An out-of-range duration surfaces as a coercion error, not OverflowError."""
        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("test_field", "1e20", timedelta, "TEST_FIELD")
        assert "Duration out of range" in str(exc_info.value)

    def test_coerce_optional_with_value(self) -> None:
        """Test coercing Optional type with value."""
        result = coerce_value("test_field", "123", int | None, "TEST_FIELD")
        assert result == 123

    def test_coerce_optional_with_none(self) -> None:
        """Test coercing Optional type with None."""
        result = coerce_value("test_field", None, int | None, "TEST_FIELD")
        assert result is None

    def test_coerce_optional_with_empty_string(self) -> None:
        """Test coercing Optional type with empty string."""
        result = coerce_value("test_field", "", int | None, "TEST_FIELD")
        assert result is None

    def test_coerce_list_str(self) -> None:
        """Test coercing to list[str]."""
        result = coerce_value("test_field", "a,b,c", list[str], "TEST_FIELD")
        assert result == ["a", "b", "c"]

    def test_coerce_list_int(self) -> None:
        """Test coercing to list[int]."""
        result = coerce_value("test_field", "1,2,3", list[int], "TEST_FIELD")
        assert result == [1, 2, 3]

    def test_coerce_set_str(self) -> None:
        """Test coercing to set[str]."""
        result = coerce_value("test_field", "a,b,c", set[str], "TEST_FIELD")
        assert result == {"a", "b", "c"}

    def test_coerce_tuple_str(self) -> None:
        """Test coercing to tuple[str, ...]."""
        result = coerce_value("test_field", "a,b,c", tuple[str, ...], "TEST_FIELD")
        assert result == ("a", "b", "c")

    def test_coerce_dict_str_str(self) -> None:
        """Test coercing to dict[str, str]."""
        result = coerce_value("test_field", "key1=val1,key2=val2", dict[str, str], "TEST_FIELD")
        assert result == {"key1": "val1", "key2": "val2"}

    def test_coerce_literal_type(self) -> None:
        """Test coercing to Literal type."""
        result = coerce_value("test_field", "dev", Literal["dev", "prod"], "TEST_FIELD")
        assert result == "dev"

    def test_coerce_unsupported_type(self) -> None:
        """Test coercing to unsupported type raises error."""

        class CustomType:
            pass

        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("test_field", "value", CustomType, "TEST_FIELD")
        assert "Unsupported type" in str(exc_info.value)

    def test_coerce_secret_str_type(self) -> None:
        """Test coercing to SecretStr type."""
        result = coerce_value("test_field", "secret_password", SecretStr, "TEST_FIELD")
        assert isinstance(result, SecretStr)
        assert result.get_secret_value() == "secret_password"

    def test_coerce_http_url_type(self) -> None:
        """Test coercing to HttpUrl type."""
        result = coerce_value("test_field", "https://example.com", HttpUrl, "TEST_FIELD")
        assert isinstance(result, HttpUrl)

    def test_coerce_http_url_invalid(self) -> None:
        """Test coercing invalid HttpUrl raises error."""
        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("test_field", "not-a-url", HttpUrl, "TEST_FIELD")
        assert "TEST_FIELD" in str(exc_info.value)

    def test_coerce_postgres_dsn_type(self) -> None:
        """Test coercing to PostgresDsn type."""
        result = coerce_value(
            "test_field",
            "postgresql://user:pass@localhost/db",
            PostgresDsn,
            "TEST_FIELD",
        )
        assert isinstance(result, PostgresDsn)

    def test_coerce_postgres_dsn_invalid(self) -> None:
        """Test coercing invalid PostgresDsn raises error."""
        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("test_field", "not-a-dsn", PostgresDsn, "TEST_FIELD")
        assert "TEST_FIELD" in str(exc_info.value)

    def test_coerce_redis_dsn_type(self) -> None:
        """Test coercing to RedisDsn type."""
        result = coerce_value("test_field", "redis://localhost:6379/0", RedisDsn, "TEST_FIELD")
        assert isinstance(result, RedisDsn)

    def test_coerce_redis_dsn_invalid(self) -> None:
        """Test coercing invalid RedisDsn raises error."""
        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("test_field", "not-a-dsn", RedisDsn, "TEST_FIELD")
        assert "TEST_FIELD" in str(exc_info.value)

    def test_coerce_json_type(self) -> None:
        """Test coercing to Json type."""
        # At runtime Json[dict] is a class (metaclass __getitem__), i.e. a valid
        # type form. pyright mistypes the alias expression as GenericAlias, which
        # its provisional TypeForm support rejects — assert the real type.
        result = coerce_value(
            "test_field",
            '{"key": "value"}',
            cast("TypeForm[Any]", Json[dict]),
            "TEST_FIELD",
        )
        assert result == {"key": "value"}

    def test_rejects_non_bool_sensitive_option(self) -> None:
        invalid: Any = ["hunter2"]

        with pytest.raises(TypeError) as exc_info:
            coerce_value("value", "x", str, "VALUE", sensitive=invalid)

        message = str(exc_info.value)
        assert "sensitive" in message
        assert "list" in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")


class TestApplyStrip:
    def test_rejects_invalid_mode_type(self) -> None:
        invalid: Any = ["hunter2"]

        with pytest.raises(TypeError) as exc_info:
            apply_strip(" value ", invalid)

        message = str(exc_info.value)
        assert "mode" in message
        assert "list" in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")


class TestCoerceBool:
    """Tests for _coerce_bool function."""

    def test_coerce_bool_true_values(self) -> None:
        """Test all true boolean values."""
        true_values = ["true", "1", "yes", "on", "t", "y", "TRUE", "Yes", "ON"]
        for value in true_values:
            result = _coerce_bool("field", value, "ENV_VAR")
            assert result is True, f"Failed for value: {value}"

    def test_coerce_bool_false_values(self) -> None:
        """Test all false boolean values."""
        false_values = ["false", "0", "no", "off", "f", "n", "", "FALSE", "No", "OFF"]
        for value in false_values:
            result = _coerce_bool("field", value, "ENV_VAR")
            assert result is False, f"Failed for value: {value}"

    def test_coerce_bool_with_whitespace(self) -> None:
        """Test boolean coercion strips whitespace."""
        assert _coerce_bool("field", "  true  ", "ENV_VAR") is True
        assert _coerce_bool("field", "  false  ", "ENV_VAR") is False

    def test_coerce_bool_whitespace_only_is_false(self) -> None:
        """Direct bool coercion keeps its empty-string mapping; only loading makes it unset."""
        assert _coerce_bool("field", "   ", "ENV_VAR") is False
        assert coerce_value("field", "   ", bool, "ENV_VAR") is False

    def test_coerce_bool_invalid_value(self) -> None:
        """Test invalid boolean value raises error."""
        with pytest.raises(TypeCoercionError) as exc_info:
            _coerce_bool("field", "invalid", "ENV_VAR")
        assert "Invalid boolean value" in str(exc_info.value)


class TestCoerceLiteral:
    """Tests for _coerce_literal function."""

    def test_coerce_literal_valid_value(self) -> None:
        """Test coercing valid literal value."""
        result = _coerce_literal("field", "dev", Literal["dev", "staging", "prod"], "ENV_VAR")
        assert result == "dev"

    def test_coerce_literal_invalid_value(self) -> None:
        """Test coercing invalid literal value raises error."""
        with pytest.raises(TypeCoercionError) as exc_info:
            _coerce_literal("field", "invalid", Literal["dev", "prod"], "ENV_VAR")
        assert "must be one of" in str(exc_info.value)

    def test_coerce_literal_none_value(self) -> None:
        """Test coercing None to literal raises error."""
        with pytest.raises(TypeCoercionError) as exc_info:
            _coerce_literal("field", None, Literal["dev", "prod"], "ENV_VAR")
        assert "cannot be None" in str(exc_info.value)

    def test_coerce_literal_empty_string_allowed(self) -> None:
        """Empty string is accepted when '' is an allowed Literal member."""
        result = _coerce_literal("field", "", Literal["", "dev", "prod"], "ENV_VAR")
        assert result == ""

    def test_coerce_literal_empty_string_rejected_when_not_member(self) -> None:
        """Empty string is rejected when '' is not an allowed Literal member."""
        with pytest.raises(TypeCoercionError) as exc_info:
            _coerce_literal("field", "", Literal["dev", "prod"], "ENV_VAR")
        assert "must be one of" in str(exc_info.value)

    def test_coerce_literal_integer_member(self) -> None:
        """An int member matches its decimal spelling and coerces to int."""
        result = coerce_value("field", "2", _type_form(Literal[2, 3]), "ENV_VAR")

        assert result == 2
        assert type(result) is int
        assert coerce_value("field", " 3 ", _type_form(Literal[2, 3]), "ENV_VAR") == 3

    def test_coerce_literal_bool_members_share_the_boolean_vocabulary(self) -> None:
        """A bool member accepts the same spellings a plain bool field does."""
        field_type = _type_form(Literal[True, False])

        assert coerce_value("field", "true", field_type, "ENV_VAR") is True
        assert coerce_value("field", "0", field_type, "ENV_VAR") is False
        assert coerce_value("field", " YES ", field_type, "ENV_VAR") is True

    @pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "whitespace"])
    def test_coerce_literal_never_maps_a_blank_value_to_false(self, blank: str) -> None:
        """A blank value never selects the False member of a Literal."""
        with pytest.raises(TypeCoercionError, match="must be one of"):
            coerce_value("field", blank, _type_form(Literal[True, False]), "ENV_VAR")

    def test_coerce_literal_enum_members_match_value_and_name(self) -> None:
        """StrEnum and IntEnum members coerce by their own enum matching rules."""

        class Region(StrEnum):
            US = "us"
            EU = "eu"

        assert coerce_value("field", "us", _type_form(Literal[Region.US]), "ENV_VAR") is Region.US
        assert (
            coerce_value("field", "high", _type_form(Literal[_Priority.HIGH]), "ENV_VAR")
            is _Priority.HIGH
        )
        assert (
            coerce_value("field", "1", _type_form(Literal[_Priority.LOW]), "ENV_VAR")
            is _Priority.LOW
        )

    def test_coerce_literal_combined_intflag_member_matches_its_numeric_value(self) -> None:
        """A named combined IntFlag member uses the shared numeric Enum spelling."""

        class Permission(IntFlag):
            READ = 1
            WRITE = 2
            READ_WRITE = 3

        result = coerce_value("field", "3", _type_form(Literal[Permission.READ_WRITE]), "ENV_VAR")

        assert result is Permission.READ_WRITE

    def test_coerce_literal_rejects_a_non_member_of_the_same_enum(self) -> None:
        """Only the Literal's own members match, never their siblings."""

        class Region(StrEnum):
            US = "us"
            EU = "eu"

        with pytest.raises(TypeCoercionError, match="must be one of"):
            coerce_value("field", "eu", _type_form(Literal[Region.US]), "ENV_VAR")
        with pytest.raises(TypeCoercionError, match="must be one of"):
            coerce_value("field", "2", _type_form(Literal[_Priority.LOW]), "ENV_VAR")

    def test_coerce_literal_bytes_member_matches_utf8_encoding(self) -> None:
        """A bytes member matches the UTF-8 encoding of the external value."""
        assert coerce_value("field", "x", _type_form(Literal[b"x"]), "ENV_VAR") == b"x"
        with pytest.raises(TypeCoercionError, match="must be one of"):
            coerce_value("field", "y", _type_form(Literal[b"x"]), "ENV_VAR")

    def test_coerce_literal_bytes_member_treats_an_unencodable_input_as_no_match(self) -> None:
        """A lone surrogate from the environment is a non-match, not an encoding crash."""
        with pytest.raises(TypeCoercionError, match="must be one of"):
            coerce_value("field", "\udcff", _type_form(Literal[b"x"]), "ENV_VAR")

    def test_coerce_literal_none_member_has_no_external_spelling(self) -> None:
        """A None member never matches, and a blank value never becomes None."""
        assert coerce_value("field", "a", _type_form(Literal[None, "a"]), "ENV_VAR") == "a"
        with pytest.raises(TypeCoercionError, match="must be one of"):
            coerce_value("field", "", _type_form(Literal[None, "a"]), "ENV_VAR")

    def test_coerce_literal_plain_str_member_wins_over_an_equal_member(self) -> None:
        """An exact str member keeps its plain-string match ahead of other types."""
        assert coerce_value("field", "1", _type_form(Literal[1, "1"]), "ENV_VAR") == "1"
        assert coerce_value("field", "x", _type_form(Literal[b"x", "x"]), "ENV_VAR") == "x"

    @pytest.mark.parametrize(
        ("field_type", "value", "matched_types"),
        [
            pytest.param(Literal[1, True], "1", "bool, int", id="int-bool"),
            pytest.param(Literal[True, 1], "1", "bool, int", id="bool-int"),
            pytest.param(Literal[0, False], "0", "bool, int", id="zero-false"),
            pytest.param(Literal[False, 0], "0", "bool, int", id="false-zero"),
            pytest.param(Literal[1, _Priority.LOW], "1", "_Priority, int", id="int-intenum"),
            pytest.param(Literal[_Priority.LOW, 1], "1", "_Priority, int", id="intenum-int"),
        ],
    )
    def test_coerce_literal_rejects_ambiguous_multi_type_matches(
        self, field_type: object, value: str, matched_types: str
    ) -> None:
        """Every matching type is a distinct match, so a collision fails closed."""
        with pytest.raises(TypeCoercionError, match="Ambiguous value") as exc_info:
            coerce_value("field", value, _type_form(field_type), "ENV_VAR")

        assert f"matches members of type {matched_types}" in str(exc_info.value)

    def test_coerce_literal_ambiguity_message_is_declaration_order_independent(self) -> None:
        """Reversing colliding members changes neither the error nor its diagnostic text."""
        errors = []
        for field_type in (Literal[1, True], Literal[True, 1]):
            with pytest.raises(TypeCoercionError) as exc_info:
                coerce_value("field", "1", _type_form(field_type), "ENV_VAR")
            errors.append(str(exc_info.value))

        assert errors[0] == errors[1]

    def test_coerce_literal_ambiguity_redacts_sensitive_enum_members(self) -> None:
        """An ambiguous match under a sensitive member leaks neither input nor secrets."""

        class First(Enum):
            TOKEN = SecretStr("hunter2-first")

        class Second(Enum):
            TOKEN = SecretStr("hunter2-second")

        field_type = _type_form(Literal[First.TOKEN, Second.TOKEN])

        with pytest.raises(TypeCoercionError, match="Ambiguous value") as exc_info:
            coerce_value("field", "token", field_type, "ENV_VAR")

        err = exc_info.value
        assert isinstance(err.value, SecretStr)
        assert err.value.get_secret_value() == "**********"
        assert "hunter2" not in str(err)
        assert "token" not in str(err).lower()

    def test_coerce_literal_no_match_redacts_a_sensitive_dsn_member(self) -> None:
        """A no-match error masks both the input and a DSN-wrapping member."""

        class Endpoint(Enum):
            PRIMARY = HttpUrl("https://user:hunter2@example.com")

        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("field", "nope", _type_form(Literal[Endpoint.PRIMARY]), "ENV_VAR")

        err = exc_info.value
        assert isinstance(err.value, SecretStr)
        assert "must be one of the allowed sensitive values" in err.error_msg
        assert "hunter2" not in str(err)
        assert "nope" not in str(err)

    def test_case_sensitive_literal_matching_is_the_default(self) -> None:
        """Without a case-insensitive field declaration, member spelling is exact."""
        with pytest.raises(TypeCoercionError, match="must be one of"):
            coerce_value("field", "debug", _type_form(Literal["DEBUG"]), "ENV_VAR")

    def test_case_insensitive_literal_returns_the_declared_spelling(self) -> None:
        """A case-insensitive match normalizes to the member as declared."""
        field_info = Field(case_sensitive=False)

        result = coerce_value(
            "field",
            "debug",
            _type_form(Literal["DEBUG", "INFO"]),
            "ENV_VAR",
            field_info,
        )

        assert result == "DEBUG"
        assert type(result) is str

    def test_case_insensitive_literal_matches_through_unicode_casefold(self) -> None:
        """``str.casefold()`` — not ``lower()`` — decides the match."""
        result = coerce_value(
            "field",
            "STRASSE",
            _type_form(Literal["Straße"]),
            "ENV_VAR",
            Field(case_sensitive=False),
        )

        assert result == "Straße"

    def test_case_insensitive_literal_keeps_non_string_members_matched_exactly(self) -> None:
        """A mixed Literal folds only its plain-string members."""
        field_type = _type_form(Literal[1, "auto"])
        field_info = Field(case_sensitive=False)

        assert coerce_value("field", "AUTO", field_type, "ENV_VAR", field_info) == "auto"
        assert coerce_value("field", "1", field_type, "ENV_VAR", field_info) == 1

    def test_case_insensitive_literal_survives_the_optional_unwrap(self) -> None:
        """An Optional Literal keeps case-insensitive matching through the union path."""
        result = coerce_value(
            "field",
            "debug",
            _type_form(Literal["DEBUG", "INFO"] | None),
            "ENV_VAR",
            Field(case_sensitive=False),
        )

        assert result == "DEBUG"

    def test_case_insensitive_literal_rejects_a_non_member(self) -> None:
        """Casefolding widens the accepted spelling, not the accepted members."""
        with pytest.raises(TypeCoercionError, match="must be one of"):
            coerce_value(
                "field",
                "trace",
                _type_form(Literal["DEBUG", "INFO"]),
                "ENV_VAR",
                Field(case_sensitive=False),
            )


class TestCoerceGeneric:
    """Tests for _coerce_generic function."""

    def test_coerce_generic_empty_list(self) -> None:
        """Test coercing empty string to list."""
        result = _coerce_generic("field", "", list[str], list, "ENV_VAR")
        assert result == []

    def test_coerce_generic_none_list(self) -> None:
        """Test coercing None to list."""
        result = _coerce_generic("field", None, list[str], list, "ENV_VAR")
        assert result == []

    def test_coerce_generic_empty_set(self) -> None:
        """Test coercing empty string to set."""
        result = _coerce_generic("field", "", set[str], set, "ENV_VAR")
        assert result == set()

    def test_coerce_generic_empty_tuple(self) -> None:
        """Test coercing empty string to tuple."""
        result = _coerce_generic("field", "", tuple[str, ...], tuple, "ENV_VAR")
        assert result == ()

    def test_coerce_generic_empty_dict(self) -> None:
        """Test coercing empty string to dict."""
        result = _coerce_generic("field", "", dict[str, str], dict, "ENV_VAR")
        assert result == {}

    def test_coerce_generic_unsupported_type(self) -> None:
        """Test coercing to unsupported generic type raises error."""
        with pytest.raises(TypeCoercionError) as exc_info:
            _coerce_generic("field", "value", frozenset[str], frozenset, "ENV_VAR")
        assert "Unsupported generic type" in str(exc_info.value)

    def test_coerce_generic_unsupported_type_with_none(self) -> None:
        """Test coercing None to unsupported generic type returns None."""
        result = _coerce_generic("field", None, frozenset[str], frozenset, "ENV_VAR")
        assert result is None


class TestCoerceList:
    """Tests for _coerce_list function."""

    def test_coerce_list_empty_string(self) -> None:
        """Test coercing empty string returns empty list."""
        result = _coerce_list("field", "", (str,), "ENV_VAR")
        assert result == []

    def test_coerce_list_no_type_args(self) -> None:
        """Test coercing list without type arguments."""
        result = _coerce_list("field", "a,b,c", (), "ENV_VAR")
        assert result == ["a", "b", "c"]

    def test_coerce_list_with_custom_separator(self) -> None:
        """Test coercing list with custom separator."""
        result = _coerce_list("field", "a|b|c", (str,), "ENV_VAR", separator="|")
        assert result == ["a", "b", "c"]

    def test_coerce_list_with_whitespace(self) -> None:
        """Test coercing list strips whitespace."""
        result = _coerce_list("field", " a , b , c ", (str,), "ENV_VAR")
        assert result == ["a", "b", "c"]

    def test_coerce_list_element_coercion_error(self) -> None:
        """Test list element coercion error."""
        with pytest.raises(TypeCoercionError) as exc_info:
            _coerce_list("field", "1,2,invalid", (int,), "ENV_VAR")
        assert "Failed to coerce list element" in str(exc_info.value)


class TestCoerceSet:
    """Tests for _coerce_set function."""

    def test_coerce_set_deduplication(self) -> None:
        """Test set deduplicates values."""
        result = _coerce_set("field", "a,b,a,c,b", (str,), "ENV_VAR")
        assert result == {"a", "b", "c"}

    def test_coerce_set_empty(self) -> None:
        """Test coercing empty string to set."""
        result = _coerce_set("field", "", (str,), "ENV_VAR")
        assert result == set()


class TestCoerceTuple:
    """Tests for _coerce_tuple function."""

    def test_coerce_tuple_variadic_basic(self) -> None:
        """Test coercing to a variadic tuple[str, ...]."""
        result = _coerce_tuple("field", "a,b,c", (str, ...), "ENV_VAR")
        assert result == ("a", "b", "c")
        assert isinstance(result, tuple)

    def test_coerce_tuple_variadic_empty(self) -> None:
        """Test coercing empty string to a variadic tuple[str, ...]."""
        result = _coerce_tuple("field", "", (str, ...), "ENV_VAR")
        assert result == ()

    def test_coerce_tuple_empty_annotation(self) -> None:
        """tuple[()] and typing.Tuple[()] accept only an empty string and reject non-empty input."""
        for empty_tuple_type in (
            tuple[()],
            typing.Tuple[()],  # noqa: UP006  # tests legacy typing.Tuple[()] runtime shape
        ):
            assert coerce_value("field", "", empty_tuple_type, "ENV_VAR") == ()
            with pytest.raises(TypeCoercionError, match=r"0 element.*received 1"):
                coerce_value("field", "a", empty_tuple_type, "ENV_VAR")

    def test_coerce_tuple_unparameterized_typing_tuple(self) -> None:
        """Unparameterized typing.Tuple stays an arbitrary string tuple, distinct from tuple[()]."""
        bare_typing_tuple = _type_form(typing.Tuple)  # noqa: UP006  # tests legacy bare typing.Tuple runtime shape
        assert coerce_value("field", "a,b,c", bare_typing_tuple, "ENV_VAR") == ("a", "b", "c")
        assert coerce_value("field", "", bare_typing_tuple, "ENV_VAR") == ()

    def test_coerce_tuple_fixed_heterogeneous_positions(self) -> None:
        """Fixed-length tuple[int, str] coerces each position against its declared type."""
        assert coerce_value("pair", "5,6", tuple[int, str], "PAIR") == (5, "6")
        assert coerce_value("pair", "5,six", tuple[int, str], "PAIR") == (5, "six")
        assert coerce_value("pair", "5,", tuple[int, str], "PAIR") == (5, "")
        assert _coerce_tuple("pair", "5|six", (int, str), "PAIR", separator="|") == (5, "six")

    def test_coerce_tuple_fixed_single_and_optional_positions(self) -> None:
        """Single-element and optional-element fixed tuples honour their positional types."""
        assert coerce_value("single", "hello", tuple[str], "SINGLE") == ("hello",)
        assert coerce_value("pair", ",six", tuple[int | None, str], "PAIR") == (None, "six")
        with pytest.raises(TypeCoercionError, match="element at index 0"):
            coerce_value("pair", ",six", tuple[int, str], "PAIR")

    def test_coerce_tuple_fixed_length_mismatch(self) -> None:
        """Fixed-length tuples reject wrong element counts, including empty input."""
        for raw, expected_count in [("", 0), ("5", 1), ("5,six,extra", 3)]:
            with pytest.raises(TypeCoercionError, match=rf"2 element.*received {expected_count}"):
                coerce_value("pair", raw, tuple[int, str], "PAIR")

    def test_coerce_tuple_fixed_element_error_and_sensitive_redaction(self) -> None:
        """Fixed-length tuple errors mask sensitive values and detach non-sensitive swaps."""
        # Plain fixed tuple reports the failing index and element value.
        with pytest.raises(
            TypeCoercionError, match="Failed to coerce tuple element at index 0 'nope'"
        ):
            coerce_value("pair", "nope,ok", tuple[int, str], "PAIR")

        # Valid mixed sensitive fixed tuple coerces cleanly.
        coerced = coerce_value("creds", "5,hunter2", tuple[int, SecretStr], "CREDS")
        assert coerced[0] == 5
        assert isinstance(coerced[1], SecretStr)
        assert coerced[1].get_secret_value() == "hunter2"

        # Length mismatch masks the full value when any element is sensitive.
        with pytest.raises(TypeCoercionError, match=r"2 element.*received 3") as mismatch_exc:
            coerce_value("creds", "5,hunter2,extra", tuple[int, SecretStr], "CREDS")
        assert "hunter2" not in str(mismatch_exc.value)
        assert mismatch_exc.value.__cause__ is None

        # A secret misplaced into a non-sensitive slot never leaks via int()'s diagnostic.
        with pytest.raises(TypeCoercionError, match="element at index 0") as swap_exc:
            coerce_value("creds", "hunter2,5", tuple[int, SecretStr], "CREDS")
        assert "hunter2" not in str(swap_exc.value)
        assert swap_exc.value.__cause__ is None
        assert swap_exc.value.__context__ is None

        # Sensitive DSN element failure identifies the failing index without leaking password.
        with pytest.raises(
            TypeCoercionError, match="Failed to coerce tuple element at index 1"
        ) as dsn_exc:
            coerce_value(
                "creds",
                "5,mysql://user:s3cr3t@localhost/db",
                tuple[int, PostgresDsn],
                "CREDS",
            )
        assert "s3cr3t" not in str(dsn_exc.value)

        # Blank non-optional element in a sensitive tuple masks the full raw string.
        with pytest.raises(TypeCoercionError, match="element at index 0") as blank_exc:
            coerce_value("creds", ",hunter2", tuple[int, SecretStr], "CREDS")
        assert "hunter2" not in str(blank_exc.value)
        assert blank_exc.value.__cause__ is None

    def test_coerce_tuple_fixed_json_element_error_is_value_free(self) -> None:
        """Invalid Json element in a fixed tuple reports only the index with detached chain."""
        with pytest.raises(TypeCoercionError, match="element at index 1") as exc_info:
            coerce_value("pair", "5,{not-json", tuple[int, Json[dict]], "PAIR")
        assert "not-json" not in str(exc_info.value)
        assert exc_info.value.value is None
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None


class TestCoerceDict:
    """Tests for _coerce_dict function."""

    def test_coerce_dict_empty_string(self) -> None:
        """Test coercing empty string returns empty dict."""
        result = _coerce_dict("field", "", (str, str), "ENV_VAR")
        assert result == {}

    def test_coerce_dict_basic(self) -> None:
        """Test coercing basic dict."""
        result = _coerce_dict("field", "key1=val1,key2=val2", (str, str), "ENV_VAR")
        assert result == {"key1": "val1", "key2": "val2"}

    def test_coerce_dict_with_whitespace(self) -> None:
        """Test dict coercion strips whitespace."""
        result = _coerce_dict("field", " key1 = val1 , key2 = val2 ", (str, str), "ENV_VAR")
        assert result == {"key1": "val1", "key2": "val2"}

    def test_coerce_dict_with_equals_in_value(self) -> None:
        """Test dict coercion handles equals sign in value."""
        result = _coerce_dict("field", "key=val=with=equals", (str, str), "ENV_VAR")
        assert result == {"key": "val=with=equals"}

    def test_coerce_dict_typed_keys_values(self) -> None:
        """Test dict coercion with typed keys and values."""
        result = _coerce_dict("field", "1=10,2=20,3=30", (int, int), "ENV_VAR")
        assert result == {1: 10, 2: 20, 3: 30}

    def test_coerce_dict_missing_equals(self) -> None:
        """Test dict coercion error when equals sign missing."""
        with pytest.raises(TypeCoercionError) as exc_info:
            _coerce_dict("field", "key1=val1,invalid", (str, str), "ENV_VAR")
        assert "Invalid dict format" in str(exc_info.value)
        assert "Expected 'key=value'" in str(exc_info.value)

    def test_coerce_dict_coercion_error(self) -> None:
        """Test dict coercion error in key or value."""
        with pytest.raises(TypeCoercionError) as exc_info:
            _coerce_dict("field", "1=10,invalid=20", (int, int), "ENV_VAR")
        assert "Failed to coerce dict pair" in str(exc_info.value)

    def test_coerce_dict_no_type_args(self) -> None:
        """Test dict coercion without type arguments defaults to str."""
        result = _coerce_dict("field", "key=val", (), "ENV_VAR")
        assert result == {"key": "val"}

    def test_coerce_dict_partial_type_args(self) -> None:
        """Test dict coercion with only key type specified."""
        result = _coerce_dict("field", "key=val", (str,), "ENV_VAR")
        assert result == {"key": "val"}


class TestCoercionIntegration:
    """Integration tests for coercion with DotEnvConfig."""

    def test_coerce_in_config_context(self) -> None:
        """Test coercion works correctly in config context."""

        class Config(DotEnvConfig):
            name: str = Field()
            count: int = Field()
            enabled: bool = Field()
            tags: list[str] = Field()

        config = Config.load_from_dict(
            {
                "NAME": "test",
                "COUNT": "42",
                "ENABLED": "true",
                "TAGS": "tag1,tag2,tag3",
            }
        )

        assert config.name == "test"
        assert config.count == 42
        assert config.enabled is True
        assert config.tags == ["tag1", "tag2", "tag3"]

    def test_coerce_optional_fields(self) -> None:
        """Test coercion of optional fields."""

        class Config(DotEnvConfig):
            required: str = Field()
            optional_str: str | None = Field(default=None)
            optional_int: int | None = Field(default=None)

        config = Config.load_from_dict(
            {"REQUIRED": "value", "OPTIONAL_STR": "", "OPTIONAL_INT": ""}
        )

        assert config.required == "value"
        assert config.optional_str is None
        assert config.optional_int is None

    def test_coerce_with_custom_separator(self) -> None:
        """Test coercion with custom separator."""

        class Config(DotEnvConfig):
            items: list[str] = Field(separator="|")

        config = Config.load_from_dict({"ITEMS": "item1|item2|item3"})
        assert config.items == ["item1", "item2", "item3"]

    def test_coerce_complex_nested_types(self) -> None:
        """Test coercion of complex nested types."""

        class Config(DotEnvConfig):
            ports: list[int] = Field()
            settings: dict[str, int] = Field()

        config = Config.load_from_dict(
            {"PORTS": "8000,8001,8002", "SETTINGS": "timeout=30,retries=3"}
        )

        assert config.ports == [8000, 8001, 8002]
        assert config.settings == {"timeout": 30, "retries": 3}


class TestContainsPathType:
    """Path detection stays safe when describe() cannot expand an alias."""

    def test_unexpandable_alias_is_not_path_containing(self) -> None:
        namespace: dict[str, Any] = {}
        exec("type Loop = Loop\n", namespace)  # the cycle needs lazy alias source

        assert contains_path_type(namespace["Loop"]) is False


class TestPathRebasing:
    """A relative Path anchors to the load's `env_dir` when the field opts in."""

    def test_relative_posix_path_joins_the_base_directory(self) -> None:
        rebased = _rebase_relative_path(
            "logs",
            PurePosixPath("logs/app"),
            Path,
            Field(resolve_relative_to="env_dir"),
            "LOGS",
            base_dir=PurePosixPath("/srv/config"),
            sensitive=False,
        )

        assert rebased == PurePosixPath("/srv/config/logs/app")
        assert type(rebased) is PurePosixPath

    def test_relative_windows_path_joins_the_base_directory(self) -> None:
        rebased = _rebase_relative_path(
            "logs",
            PureWindowsPath(r"logs\app"),
            Path,
            Field(resolve_relative_to="env_dir"),
            "LOGS",
            base_dir=PureWindowsPath("C:/srv/config"),
            sensitive=False,
        )

        assert rebased == PureWindowsPath("C:/srv/config/logs/app")
        assert type(rebased) is PureWindowsPath

    @pytest.mark.parametrize(
        ("path", "base_dir"),
        [
            pytest.param(PurePosixPath("/var/log/app"), PurePosixPath("/srv"), id="posix"),
            pytest.param(PureWindowsPath("D:/logs/app"), PureWindowsPath("C:/srv"), id="windows"),
        ],
    )
    def test_absolute_path_is_left_alone(self, path: Any, base_dir: Any) -> None:
        rebased = _rebase_relative_path(
            "logs",
            path,
            Path,
            Field(resolve_relative_to="env_dir"),
            "LOGS",
            base_dir=base_dir,
            sensitive=False,
        )

        assert rebased == path

    def test_missing_base_directory_keeps_the_relative_path(self) -> None:
        rebased = _rebase_relative_path(
            "logs",
            PurePosixPath("logs/app"),
            Path,
            Field(resolve_relative_to="env_dir"),
            "LOGS",
            base_dir=None,
            sensitive=False,
        )

        assert rebased == PurePosixPath("logs/app")

    def test_working_directory_anchor_leaves_the_path_alone(self) -> None:
        rebased = _rebase_relative_path(
            "logs",
            PurePosixPath("logs/app"),
            Path,
            Field(),
            "LOGS",
            base_dir=PurePosixPath("/srv/config"),
            sensitive=False,
        )

        assert rebased == PurePosixPath("logs/app")

    @pytest.mark.parametrize(
        "path",
        [
            pytest.param(PureWindowsPath("C:logs"), id="drive-relative"),
            pytest.param(PureWindowsPath(r"\logs"), id="root-relative"),
        ],
    )
    def test_windows_drive_and_root_relative_paths_are_rejected(self, path: Any) -> None:
        with pytest.raises(TypeCoercionError) as exc_info:
            _rebase_relative_path(
                "logs",
                path,
                Path,
                Field(resolve_relative_to="env_dir"),
                "LOGS",
                base_dir=PureWindowsPath("C:/srv/config"),
                sensitive=False,
            )

        message = str(exc_info.value)
        assert "drive-relative or root-relative" in message
        assert str(path) in message

    def test_sensitive_rejection_masks_the_path_and_detaches_the_chain(self) -> None:
        secret_segment = "campaign-vault"

        try:
            raise RuntimeError(f"ambient failure containing {secret_segment}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                _rebase_relative_path(
                    "logs",
                    PureWindowsPath(f"C:{secret_segment}\\logs"),
                    Path,
                    Field(resolve_relative_to="env_dir", sensitive=True),
                    "LOGS",
                    base_dir=PureWindowsPath("C:/srv/config"),
                    sensitive=True,
                )

        assert_secret_absent_from_chain(exc_info.value, secret_segment)
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_direct_coercion_anchors_to_a_supplied_base(self, tmp_path: Path) -> None:
        coerced = coerce_value(
            "log",
            "logs/app",
            Path,
            "LOG",
            Field(resolve_relative_to="env_dir"),
            base_dir=tmp_path,
        )

        assert coerced == (tmp_path / "logs/app").resolve()

    def test_direct_coercion_without_a_base_keeps_the_working_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)

        coerced = coerce_value("log", "logs/app", Path, "LOG", Field(resolve_relative_to="env_dir"))

        assert coerced == (tmp_path / "logs/app").resolve()

    def test_the_working_directory_anchor_ignores_a_supplied_base(self, tmp_path: Path) -> None:
        coerced = coerce_value("log", "logs/app", Path, "LOG", Field(), base_dir=tmp_path)

        assert coerced == Path("logs/app").resolve()

    @pytest.mark.parametrize(
        ("field_type", "raw_value", "shape"),
        [
            pytest.param(Path | None, "logs/app", "scalar", id="optional"),
            pytest.param(list[Path], "logs/app,cache/raw", "list", id="list"),
            pytest.param(set[Path], "logs/app,cache/raw", "set", id="set"),
            pytest.param(tuple[Path, ...], "logs/app,cache/raw", "tuple", id="variadic-tuple"),
            pytest.param(tuple[Path, str], "logs/app,raw", "fixed-tuple", id="fixed-tuple"),
            pytest.param(dict[str, Path], "logs=logs/app", "dict", id="dict-value"),
            pytest.param(dict[Path, str], "logs/app=value", "dict-key", id="dict-key"),
        ],
    )
    def test_optional_and_collection_values_anchor_each_path(
        self, tmp_path: Path, field_type: Any, raw_value: str, shape: str
    ) -> None:
        anchored_log = (tmp_path / "logs/app").resolve()
        anchored_cache = (tmp_path / "cache/raw").resolve()

        coerced = coerce_value(
            "paths",
            raw_value,
            field_type,
            "PATHS",
            Field(resolve_relative_to="env_dir"),
            base_dir=tmp_path,
        )

        assert (
            coerced
            == {
                "scalar": anchored_log,
                "list": [anchored_log, anchored_cache],
                "set": {anchored_log, anchored_cache},
                "tuple": (anchored_log, anchored_cache),
                "fixed-tuple": (anchored_log, "raw"),
                "dict": {"logs": anchored_log},
                "dict-key": {anchored_log: "value"},
            }[shape]
        )

    def test_tilde_path_is_expanded_not_anchored(self, tmp_path: Path) -> None:
        coerced = coerce_value(
            "log",
            "~/logs",
            Path,
            "LOG",
            Field(resolve_relative_to="env_dir"),
            base_dir=tmp_path,
        )

        assert coerced == (Path.home() / "logs").resolve()

    def test_a_rebased_path_is_resolved_exactly_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_resolve = Path.resolve
        resolve_calls = 0

        def counting_resolve(self: Path) -> Path:
            nonlocal resolve_calls
            resolve_calls += 1
            return real_resolve(self)

        monkeypatch.setattr(Path, "resolve", counting_resolve)

        coerce_value(
            "log",
            "logs/app",
            Path,
            "LOG",
            Field(resolve_relative_to="env_dir"),
            base_dir=tmp_path,
        )

        assert resolve_calls == 1
