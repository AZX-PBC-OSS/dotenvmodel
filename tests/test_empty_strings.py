"""Tests for empty and whitespace-only external value handling."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional
from uuid import UUID

import pytest

from dotenvmodel import ConstraintViolationError, DotEnvConfig, Field, MissingFieldError


class TestEmptyStringHandling:
    """Test that empty strings are handled correctly."""

    def test_empty_string_for_str_field(self) -> None:
        """Test that empty string is preserved for str fields."""

        class Config(DotEnvConfig):
            value: str = Field()

        config = Config.load_from_dict({"VALUE": ""})
        assert config.value == ""
        assert isinstance(config.value, str)

    def test_empty_string_in_list(self) -> None:
        """Test that empty strings are preserved in lists."""

        class Config(DotEnvConfig):
            items: list[str] = Field()

        config = Config.load_from_dict({"ITEMS": "foo,,bar"})
        assert config.items == ["foo", "", "bar"]

    def test_multiple_empty_strings_in_list(self) -> None:
        """Test multiple consecutive empty strings in list."""

        class Config(DotEnvConfig):
            items: list[str] = Field()

        config = Config.load_from_dict({"ITEMS": "a,,,b"})
        assert config.items == ["a", "", "", "b"]

    def test_empty_string_at_start_of_list(self) -> None:
        """Test empty string at the start of a list."""

        class Config(DotEnvConfig):
            items: list[str] = Field()

        config = Config.load_from_dict({"ITEMS": ",a,b"})
        assert config.items == ["", "a", "b"]

    def test_empty_string_at_end_of_list(self) -> None:
        """Test empty string at the end of a list."""

        class Config(DotEnvConfig):
            items: list[str] = Field()

        config = Config.load_from_dict({"ITEMS": "a,b,"})
        assert config.items == ["a", "b", ""]

    def test_empty_string_in_set(self) -> None:
        """Test that empty strings are preserved in sets."""

        class Config(DotEnvConfig):
            items: set[str] = Field()

        config = Config.load_from_dict({"ITEMS": "foo,,bar"})
        assert config.items == {"foo", "", "bar"}

    def test_empty_string_in_tuple(self) -> None:
        """Test that empty strings are preserved in tuples."""

        class Config(DotEnvConfig):
            items: tuple[str, ...] = Field()

        config = Config.load_from_dict({"ITEMS": "foo,,bar"})
        assert config.items == ("foo", "", "bar")

    def test_empty_string_with_default(self) -> None:
        """Test empty string overrides default value."""

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        config = Config.load_from_dict({"VALUE": ""})
        assert config.value == ""

    def test_empty_string_optional_field(self) -> None:
        """Test empty string for optional str field."""

        class Config(DotEnvConfig):
            value: str | None = Field()

        # Empty string should become None for Optional fields
        config = Config.load_from_dict({"VALUE": ""})
        assert config.value is None

    def test_empty_string_not_same_as_missing(self) -> None:
        """Test that empty string is different from missing value."""

        class Config(DotEnvConfig):
            value: str = Field(default="default")

        # Empty string provided
        config1 = Config.load_from_dict({"VALUE": ""})
        assert config1.value == ""

        # No value provided - uses default
        config2 = Config.load_from_dict({})
        assert config2.value == "default"

    def test_only_empty_strings_list(self) -> None:
        """Test list containing only empty strings."""

        class Config(DotEnvConfig):
            items: list[str] = Field()

        config = Config.load_from_dict({"ITEMS": ",,"})
        assert config.items == ["", "", ""]

    def test_empty_string_with_validation(self) -> None:
        """Test that empty string can pass min_length validation."""

        class Config(DotEnvConfig):
            value: str = Field(min_length=0)

        config = Config.load_from_dict({"VALUE": ""})
        assert config.value == ""

    def test_empty_string_fails_min_length(self) -> None:
        """Test that empty string fails min_length > 0."""
        from dotenvmodel import ConstraintViolationError

        class Config(DotEnvConfig):
            value: str = Field(min_length=1)

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"VALUE": ""})

    def test_whitespace_only_not_empty(self) -> None:
        """Test that whitespace-only strings are preserved (after strip)."""

        class Config(DotEnvConfig):
            items: list[str] = Field()

        # Spaces around items are stripped, but empty items remain
        config = Config.load_from_dict({"ITEMS": " a , , b "})
        assert config.items == ["a", "", "b"]


_WHITESPACE_VALUES = [
    pytest.param("   ", id="spaces"),
    pytest.param("\t\n", id="tabs_newline"),
]

_STRIP_MODES = [
    pytest.param(False, id="default_strip"),
    pytest.param(True, id="class_strip"),
]

_NON_STRING_SCALAR_TYPES = [
    pytest.param(bool, id="bool"),
    pytest.param(int, id="int"),
    pytest.param(float, id="float"),
    pytest.param(Decimal, id="decimal"),
    pytest.param(UUID, id="uuid"),
    pytest.param(datetime, id="datetime"),
    pytest.param(timedelta, id="timedelta"),
    pytest.param(Path, id="path"),
]

_OPTIONAL_NON_STRING_SCALAR_TYPES = [
    pytest.param(bool | None, id="bool"),
    pytest.param(int | None, id="int"),
    pytest.param(float | None, id="float"),
    pytest.param(Decimal | None, id="decimal"),
    pytest.param(UUID | None, id="uuid"),
    pytest.param(datetime | None, id="datetime"),
    pytest.param(timedelta | None, id="timedelta"),
    pytest.param(Path | None, id="path"),
]


def _config_class(
    field_type: Any, *, strip_strings: bool = False, **field_kwargs: Any
) -> type[DotEnvConfig]:
    """Build a config class with one ``value`` field of ``field_type``."""
    namespace: dict[str, Any] = {
        "strip_strings": strip_strings,
        "__annotations__": {"value": field_type},
        "value": Field(**field_kwargs),
    }
    return type("Config", (DotEnvConfig,), namespace)


class TestWhitespaceOnlyExternalValue:
    """A whitespace-only external value is unset for a non-string scalar.

    It normalizes onto the same unset path as an empty value, independently of
    ``strip_strings``: ``_coerce_bool`` alone would invert a ``True`` default,
    and every other scalar would raise instead of resolving its default.
    """

    @pytest.mark.parametrize("strip_strings", _STRIP_MODES)
    @pytest.mark.parametrize("raw", _WHITESPACE_VALUES)
    def test_every_non_string_scalar_default_applies(self, raw: str, strip_strings: bool) -> None:
        """Each supported non-string scalar type resolves its typed default."""
        default_identifier = UUID("12345678-1234-5678-1234-567812345678")
        default_started = datetime(2024, 1, 15, 10, 30, tzinfo=UTC)
        strip_default = strip_strings

        class Config(DotEnvConfig):
            strip_strings: bool = strip_default

            flag: bool = Field(default=True)
            port: int = Field(default=7)
            ratio: float = Field(default=0.5)
            amount: Decimal = Field(default=Decimal("1.25"))
            identifier: UUID = Field(default=default_identifier)
            started: datetime = Field(default=default_started)
            ttl: timedelta = Field(default=timedelta(minutes=5))
            log_dir: Path = Field(default=Path("/var/log"))

        config = Config.load_from_dict(
            {
                "FLAG": raw,
                "PORT": raw,
                "RATIO": raw,
                "AMOUNT": raw,
                "IDENTIFIER": raw,
                "STARTED": raw,
                "TTL": raw,
                "LOG_DIR": raw,
            }
        )

        assert config.flag is True
        assert config.port == 7
        assert config.ratio == 0.5
        assert config.amount == Decimal("1.25")
        assert config.identifier == default_identifier
        assert config.started == default_started
        assert config.ttl == timedelta(minutes=5)
        assert config.log_dir == Path("/var/log")

    @pytest.mark.parametrize("strip_strings", _STRIP_MODES)
    def test_default_factory_applies(self, strip_strings: bool) -> None:
        """A whitespace-only value invokes the default_factory like an empty one."""
        factory_calls: list[int] = []

        def factory() -> int:
            factory_calls.append(7)
            return 7

        config = _config_class(
            int, strip_strings=strip_strings, default_factory=factory
        ).load_from_dict({"VALUE": "   "})

        assert config.dict()["value"] == 7
        assert factory_calls == [7]

    @pytest.mark.parametrize("strip_strings", _STRIP_MODES)
    def test_constraints_run_on_resolved_default(self, strip_strings: bool) -> None:
        """The resolved default is validated, so an invalid one still fails."""
        config_cls = _config_class(int, strip_strings=strip_strings, default=0, ge=1)

        with pytest.raises(ConstraintViolationError):
            config_cls.load_from_dict({"VALUE": "   "})

    @pytest.mark.parametrize("strip_strings", _STRIP_MODES)
    @pytest.mark.parametrize("raw", _WHITESPACE_VALUES)
    @pytest.mark.parametrize("field_type", _NON_STRING_SCALAR_TYPES)
    def test_required_scalar_raises_missing_field_error(
        self, field_type: type, raw: str, strip_strings: bool
    ) -> None:
        """A required non-optional non-string scalar treats whitespace as missing."""
        config_cls = _config_class(field_type, strip_strings=strip_strings)

        with pytest.raises(MissingFieldError):
            config_cls.load_from_dict({"VALUE": raw})

    @pytest.mark.parametrize("strip_strings", _STRIP_MODES)
    @pytest.mark.parametrize("raw", _WHITESPACE_VALUES)
    @pytest.mark.parametrize("field_type", _OPTIONAL_NON_STRING_SCALAR_TYPES)
    def test_optional_scalar_yields_none(
        self, field_type: Any, raw: str, strip_strings: bool
    ) -> None:
        """An Optional non-string scalar resolves whitespace to None, never a coerced value."""
        config_cls = _config_class(field_type, strip_strings=strip_strings)

        assert config_cls.load_from_dict({"VALUE": raw}).dict()["value"] is None

    def test_typing_optional_scalar_yields_none(self) -> None:
        """The typing.Optional spelling takes the same whitespace-unset path."""
        field_type = Optional[int]  # noqa: UP045

        assert _config_class(field_type).load_from_dict({"VALUE": "   "}).dict()["value"] is None
