"""Tests for empty and whitespace-only external value handling."""

import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Optional
from uuid import UUID

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    MissingFieldError,
    SecretStr,
    TypeCoercionError,
    ValidatorContext,
    field_validator,
)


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

_BLANK_VALUES = [pytest.param("", id="empty"), *_WHITESPACE_VALUES]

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
    pytest.param(date, id="date"),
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
    pytest.param(date | None, id="date"),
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


class TestRejectBlankResolvedValue:
    """`reject_blank=True` judges the value the empty-value pipeline leaves behind.

    The option is a constraint on a resolved, non-``None`` string value, so the
    existing empty-value, ``Optional``, default, strip, and unquote behaviour
    runs first and ``reject_blank`` only decides the value that survives it.
    """

    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_required_str_rejects_every_blank_value(self, raw: str) -> None:
        config_cls = _config_class(str, reject_blank=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": raw})

        assert exc_info.value.constraint == "reject_blank=True"

    @pytest.mark.parametrize("raw", _WHITESPACE_VALUES)
    def test_required_secretstr_rejects_whitespace(self, raw: str) -> None:
        config_cls = _config_class(SecretStr, reject_blank=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": raw})

        assert exc_info.value.constraint == "reject_blank=True"

    def test_required_secretstr_empty_value_stays_missing(self) -> None:
        """The empty-value path runs first: ``""`` is missing, not blank."""
        config_cls = _config_class(SecretStr, reject_blank=True)

        with pytest.raises(MissingFieldError):
            config_cls.load_from_dict({"VALUE": ""})

    @pytest.mark.parametrize("field_type", [str | None, SecretStr | None], ids=["str", "secretstr"])
    def test_optional_empty_value_resolves_none(self, field_type: Any) -> None:
        config_cls = _config_class(field_type, reject_blank=True)

        assert config_cls.load_from_dict({"VALUE": ""}).dict()["value"] is None

    @pytest.mark.parametrize("field_type", [str | None, SecretStr | None], ids=["str", "secretstr"])
    @pytest.mark.parametrize("raw", _WHITESPACE_VALUES)
    def test_optional_whitespace_is_rejected_unless_stripped(
        self, field_type: Any, raw: str
    ) -> None:
        rejected = _config_class(field_type, reject_blank=True)
        stripped = _config_class(field_type, reject_blank=True, strip=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            rejected.load_from_dict({"VALUE": raw})

        assert exc_info.value.constraint == "reject_blank=True"
        assert stripped.load_from_dict({"VALUE": raw}).dict()["value"] is None

    @pytest.mark.parametrize("field_type", [str | None, SecretStr | None], ids=["str", "secretstr"])
    def test_explicitly_required_optional_empty_value_stays_missing(self, field_type: Any) -> None:
        """Requiring an `Optional` sends ``""`` to the missing-field path, not the blank check."""
        config_cls = _config_class(field_type, reject_blank=True, default=...)

        with pytest.raises(MissingFieldError):
            config_cls.load_from_dict({"VALUE": ""})

    @pytest.mark.parametrize("field_type", [str | None, SecretStr | None], ids=["str", "secretstr"])
    def test_explicitly_required_optional_whitespace_is_rejected_unless_stripped(
        self, field_type: Any
    ) -> None:
        """Whitespace survives as a real value on a required `Optional` `str`/`SecretStr`."""
        rejected = _config_class(field_type, reject_blank=True, default=...)
        stripped = _config_class(field_type, reject_blank=True, default=..., strip=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            rejected.load_from_dict({"VALUE": "   "})

        assert exc_info.value.constraint == "reject_blank=True"
        with pytest.raises(MissingFieldError):
            stripped.load_from_dict({"VALUE": "   "})

    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_defaulted_str_rejects_a_present_blank_value(self, raw: str) -> None:
        config_cls = _config_class(str, default="fallback", reject_blank=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": raw})

        assert exc_info.value.constraint == "reject_blank=True"

    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_defaulted_secretstr_resolves_its_default(self, raw: str) -> None:
        config_cls = _config_class(
            SecretStr, default=SecretStr("fallback"), reject_blank=True, strip=True
        )

        assert (
            config_cls.load_from_dict({"VALUE": raw}).dict()["value"].get_secret_value()
            == "fallback"
        )

    def test_defaulted_secretstr_rejects_whitespace_when_stripping_is_disabled(self) -> None:
        config_cls = _config_class(
            SecretStr, default=SecretStr("fallback"), reject_blank=True, strip=False
        )

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": "   "})

        assert exc_info.value.constraint == "reject_blank=True"

    @pytest.mark.parametrize(
        ("field_type", "blank_default"),
        [(str, ""), (SecretStr, SecretStr(""))],
        ids=["str", "secretstr"],
    )
    def test_a_blank_default_is_rejected(self, field_type: Any, blank_default: Any) -> None:
        config_cls = _config_class(field_type, default=blank_default, reject_blank=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({})

        assert exc_info.value.constraint == "reject_blank=True"

    @pytest.mark.parametrize("field_type", [str, SecretStr], ids=["str", "secretstr"])
    def test_a_blank_default_factory_result_is_rejected(self, field_type: Any) -> None:
        blank = SecretStr("") if field_type is SecretStr else ""
        config_cls = _config_class(field_type, default_factory=lambda: blank, reject_blank=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({})

        assert exc_info.value.constraint == "reject_blank=True"

    def test_a_strip_char_set_that_empties_the_value_is_rejected(self) -> None:
        config_cls = _config_class(str, reject_blank=True, strip="-_")

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": "--__"})

        assert exc_info.value.constraint == "reject_blank=True"

    def test_a_strip_regex_that_empties_the_value_is_rejected(self) -> None:
        config_cls = _config_class(str, reject_blank=True, strip=re.compile(r"[-\s]"))

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": "- - "})

        assert exc_info.value.constraint == "reject_blank=True"

    @pytest.mark.parametrize(
        ("url_unquote", "rejected"),
        [(True, True), (False, False)],
        ids=["decoded-blank", "literal-escapes"],
    )
    def test_secretstr_url_unquote_decides_the_resolved_value(
        self, url_unquote: bool, rejected: bool
    ) -> None:
        config_cls = _config_class(SecretStr, reject_blank=True, url_unquote=url_unquote)

        if rejected:
            with pytest.raises(ConstraintViolationError) as exc_info:
                config_cls.load_from_dict({"VALUE": "%20%20"})

            assert exc_info.value.constraint == "reject_blank=True"
        else:
            loaded = config_cls.load_from_dict({"VALUE": "%20%20"}).dict()["value"]

            assert loaded.get_secret_value() == "%20%20"

    def test_a_before_hook_can_supply_a_non_blank_value(self) -> None:
        class Config(DotEnvConfig):
            value: str = Field(reject_blank=True)

            @field_validator("value", mode="before")
            def normalize(self, value: str, ctx: ValidatorContext) -> str:
                return "filled" if not value.strip() else value

        assert Config.load_from_dict({"VALUE": "   "}).value == "filled"

    def test_an_after_hook_never_sees_a_blank_value(self) -> None:
        seen: list[str] = []

        class Config(DotEnvConfig):
            value: str = Field(reject_blank=True)

            @field_validator("value")
            def record(self, value: str, ctx: ValidatorContext) -> str:
                seen.append(value)
                return value

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"VALUE": "   "})

        assert exc_info.value.constraint == "reject_blank=True"
        assert seen == []

    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_validate_false_skips_the_blank_check(self, raw: str) -> None:
        config_cls = _config_class(str, reject_blank=True)

        assert config_cls.load_from_dict({"VALUE": raw}, validate=False).dict()["value"] == raw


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
        default_released = date(2024, 1, 15)
        strip_default = strip_strings

        class Config(DotEnvConfig):
            strip_strings = strip_default

            flag: bool = Field(default=True)
            port: int = Field(default=7)
            ratio: float = Field(default=0.5)
            amount: Decimal = Field(default=Decimal("1.25"))
            identifier: UUID = Field(default=default_identifier)
            started: datetime = Field(default=default_started)
            released: date = Field(default=default_released)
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
                "RELEASED": raw,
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
        assert config.released == default_released
        assert config.ttl == timedelta(minutes=5)
        assert config.log_dir == Path("/var/log").resolve()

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


class _Mode(Enum):
    FAST = "fast"
    SLOW = "slow"


class TestLiteralAndEnumBlankValueUsesDefault:
    """A blank value matching no member is unset for a defaulted Literal/Enum field.

    ``Enum`` and ``Literal`` match their members before any blank-value
    handling, so an explicit ``""``/whitespace member still wins. When nothing
    matches, the value joins the same default-resolution path as the other
    non-string scalars: default or factory, string-default coercion,
    constraints, and validator hooks.
    """

    @pytest.mark.parametrize("strip_strings", _STRIP_MODES)
    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_literal_default_applies(self, raw: str, strip_strings: bool) -> None:
        """A blank value resolves a str Literal default."""
        config_cls = _config_class(
            Literal["fast", "slow"], strip_strings=strip_strings, default="fast"
        )

        assert config_cls.load_from_dict({"VALUE": raw}).dict()["value"] == "fast"

    @pytest.mark.parametrize("strip_strings", _STRIP_MODES)
    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_enum_default_applies(self, raw: str, strip_strings: bool) -> None:
        """A blank value resolves an Enum default."""
        config_cls = _config_class(_Mode, strip_strings=strip_strings, default=_Mode.SLOW)

        assert config_cls.load_from_dict({"VALUE": raw}).dict()["value"] is _Mode.SLOW

    @pytest.mark.parametrize(
        ("field_type", "default"),
        [(Literal["fast", "slow"], "fast"), (_Mode, _Mode.FAST)],
        ids=["literal", "enum"],
    )
    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_default_factory_applies(self, field_type: Any, default: Any, raw: str) -> None:
        """A blank value invokes the default_factory once and uses its result."""
        factory_calls: list[int] = []

        def factory() -> Any:
            factory_calls.append(1)
            return default

        config = _config_class(field_type, default_factory=factory).load_from_dict({"VALUE": raw})

        assert config.dict()["value"] == default
        assert factory_calls == [1]

    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_str_default_is_coerced(self, raw: str) -> None:
        """A str default reached by a blank value still goes through coercion."""
        config_cls = _config_class(_Mode, default="slow")

        assert config_cls.load_from_dict({"VALUE": raw}).dict()["value"] is _Mode.SLOW

    def test_invalid_str_default_fails_clearly(self) -> None:
        """A default the field type cannot accept is reported, never loaded verbatim."""
        config_cls = _config_class(_Mode, default="bogus")

        with pytest.raises(TypeCoercionError, match="Invalid _Mode value"):
            config_cls.load_from_dict({"VALUE": ""})

    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_constraints_run_on_resolved_default(self, raw: str) -> None:
        """The resolved default is validated, so an invalid one still fails."""
        config_cls = _config_class(Literal["a", "b"], default="a", min_length=3)

        with pytest.raises(ConstraintViolationError):
            config_cls.load_from_dict({"VALUE": raw})

    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_validate_false_skips_constraints_on_resolved_default(self, raw: str) -> None:
        """``validate=False`` resolves the default without constraint checks."""
        config_cls = _config_class(Literal["a", "b"], default="a", min_length=3)

        assert config_cls.load_from_dict({"VALUE": raw}, validate=False).dict()["value"] == "a"

    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_after_validator_runs_on_resolved_default(self, raw: str) -> None:
        """After-hooks see the resolved default, not the blank external value."""
        seen: list[Any] = []

        class Config(DotEnvConfig):
            mode: _Mode = Field(default=_Mode.FAST)

            @field_validator("mode")
            def record(self, value: _Mode, ctx: ValidatorContext) -> _Mode:
                seen.append(value)
                return value

        assert Config.load_from_dict({"MODE": raw}).mode is _Mode.FAST
        assert seen == [_Mode.FAST]

    @pytest.mark.parametrize("raw", _BLANK_VALUES)
    def test_string_default_interpolation_applies(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A blank value resolves interpolated string defaults exactly like a missing value."""
        monkeypatch.setenv("FALLBACK_MODE", "slow")
        monkeypatch.setenv("FALLBACK_LITERAL", "fast")

        class Config(DotEnvConfig):
            mode: _Mode = Field(default="${FALLBACK_MODE}")
            literal: Literal["fast", "slow"] = Field(default="${FALLBACK_LITERAL}")

        missing = Config.load_from_dict({})
        blank = Config.load_from_dict({"MODE": raw, "LITERAL": raw})

        assert (blank.mode, blank.literal) == (missing.mode, missing.literal)
        assert blank.mode is _Mode.SLOW
        assert blank.literal == "fast"

    def test_blank_ambiguity_does_not_fall_back_to_default(self) -> None:
        """A blank value matching members of multiple types remains an error."""

        class Empty(Enum):
            VALUE = ""

        class Config(DotEnvConfig):
            value: Literal[b"", Empty.VALUE] = Field(default=None)

        with pytest.raises(TypeCoercionError, match="Ambiguous value"):
            Config.load_from_dict({"VALUE": ""})

    def test_before_validator_can_turn_a_blank_value_into_a_member(self) -> None:
        """Before-hooks normalize external input before member matching and fallback."""
        seen: list[str] = []

        class Config(DotEnvConfig):
            mode: _Mode = Field(default=_Mode.FAST)

            @field_validator("mode", mode="before")
            def normalize(self, value: str, ctx: ValidatorContext) -> str:
                seen.append(value)
                return "slow" if not value.strip() else value

        assert Config.load_from_dict({"MODE": " \t"}).mode is _Mode.SLOW
        assert seen == [" \t"]

    def test_reload_uses_the_default_for_a_blank_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reload reaches the same blank-value default pipeline as the initial load."""

        class Config(DotEnvConfig):
            mode: _Mode = Field(default=_Mode.FAST)

        monkeypatch.setenv("MODE", "slow")
        config = Config.load(read_dotfiles=False)
        assert config.mode is _Mode.SLOW

        monkeypatch.setenv("MODE", "   ")

        assert config.reload().mode is _Mode.FAST

    def test_blank_process_environment_value_suppresses_a_dotfile_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A blank value in the winning layer resolves the default, never a lower value."""
        (tmp_path / ".env").write_text("MODE=slow\n")

        class Config(DotEnvConfig):
            mode: Literal["fast", "slow"] = Field(default="fast")

        # The dotfile layer is wired: without the blank environment entry this
        # load picks up its value, so the assertion below proves suppression
        # rather than an unread file.
        assert Config.load(env_dir=tmp_path, env="dev", read_environ=False).mode == "slow"

        monkeypatch.setenv("MODE", "")

        assert Config.load(env_dir=tmp_path, env="dev").mode == "fast"

    def test_blank_value_in_a_winning_dotfile_suppresses_a_lower_file(self, tmp_path: Path) -> None:
        """A blank value in the winning dotfile masks the merged lower file."""
        (tmp_path / ".env").write_text("MODE=slow\n")
        (tmp_path / ".env.dev").write_text("MODE=\n")

        class Config(DotEnvConfig):
            mode: Literal["fast", "slow"] = Field(default="fast")

        # Another environment still reads the lower file's value, so the
        # blank winning file is what masks it below.
        assert Config.load(env_dir=tmp_path, env="prod", read_environ=False).mode == "slow"

        assert Config.load(env_dir=tmp_path, env="dev", read_environ=False).mode == "fast"
