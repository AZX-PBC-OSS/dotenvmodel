"""Edge case tests for Enum handling."""

from enum import Enum, IntEnum, IntFlag, StrEnum, auto

import pytest

from dotenvmodel import DotEnvConfig, Field, TypeCoercionError


class TestIntEnum:
    """Test IntEnum support."""

    def test_int_enum_by_value(self) -> None:
        class Color(IntEnum):
            RED = 1
            GREEN = 2
            BLUE = 3

        class Config(DotEnvConfig):
            color: Color = Field()

        config = Config.load_from_dict({"COLOR": "1"})
        assert config.color == Color.RED
        assert config.color.value == 1

    def test_int_enum_by_name(self) -> None:
        class Color(IntEnum):
            RED = 1
            GREEN = 2
            BLUE = 3

        class Config(DotEnvConfig):
            color: Color = Field()

        config = Config.load_from_dict({"COLOR": "RED"})
        assert config.color == Color.RED

    def test_int_enum_name_case_insensitive(self) -> None:
        class Color(IntEnum):
            RED = 1
            GREEN = 2
            BLUE = 3

        class Config(DotEnvConfig):
            color: Color = Field()

        config = Config.load_from_dict({"COLOR": "green"})
        assert config.color == Color.GREEN

    def test_int_enum_whitespace_only_value_uses_default(self) -> None:
        """A blank value matches no IntEnum member, so the declared default applies."""

        class Color(IntEnum):
            RED = 1
            GREEN = 2
            BLUE = 3

        class Config(DotEnvConfig):
            color: Color = Field(default=Color.GREEN)

        assert Config.load_from_dict({"COLOR": "   "}).color is Color.GREEN

    def test_int_enum_whitespace_only_value_rejected_when_required(self) -> None:
        """A required IntEnum keeps rejecting a whitespace-only value."""

        class Color(IntEnum):
            RED = 1
            GREEN = 2
            BLUE = 3

        class Config(DotEnvConfig):
            color: Color = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"COLOR": "   "})

        assert exc_info.value.value == "   "


class TestIntFlagCombined:
    """Test IntFlag with combined values."""

    def test_int_flag_single(self) -> None:
        class Access(IntFlag):
            READ = 4
            WRITE = 2
            EXEC = 1

        class Config(DotEnvConfig):
            access: Access = Field()

        config = Config.load_from_dict({"ACCESS": "4"})
        assert config.access == Access.READ

    def test_int_flag_combined(self) -> None:
        class Access(IntFlag):
            READ = 4
            WRITE = 2
            EXEC = 1

        class Config(DotEnvConfig):
            access: Access = Field()

        config = Config.load_from_dict({"ACCESS": "6"})
        assert config.access == Access.READ | Access.WRITE

    def test_int_flag_all(self) -> None:
        class Access(IntFlag):
            READ = 4
            WRITE = 2
            EXEC = 1

        class Config(DotEnvConfig):
            access: Access = Field()

        config = Config.load_from_dict({"ACCESS": "7"})
        assert config.access == Access.READ | Access.WRITE | Access.EXEC

    def test_int_flag_by_name(self) -> None:
        class Access(IntFlag):
            READ = 4
            WRITE = 2
            EXEC = 1

        class Config(DotEnvConfig):
            access: Access = Field()

        config = Config.load_from_dict({"ACCESS": "READ"})
        assert config.access == Access.READ


class TestEnumAuto:
    """Test Enum with auto() values."""

    def test_auto_by_value(self) -> None:
        class Status(Enum):
            PENDING = auto()
            ACTIVE = auto()
            CLOSED = auto()

        class Config(DotEnvConfig):
            status: Status = Field()

        config = Config.load_from_dict({"STATUS": "1"})
        assert config.status == Status.PENDING

    def test_auto_by_name(self) -> None:
        class Status(Enum):
            PENDING = auto()
            ACTIVE = auto()
            CLOSED = auto()

        class Config(DotEnvConfig):
            status: Status = Field()

        config = Config.load_from_dict({"STATUS": "ACTIVE"})
        assert config.status == Status.ACTIVE


class TestEnumAliases:
    """Test Enum with alias members (duplicate values)."""

    def test_alias_by_value(self) -> None:
        class Role(Enum):
            ADMIN = "admin"
            SUPERUSER = "admin"
            USER = "user"

        class Config(DotEnvConfig):
            role: Role = Field()

        config = Config.load_from_dict({"ROLE": "admin"})
        assert config.role == Role.ADMIN

    def test_alias_by_name(self) -> None:
        class Role(Enum):
            ADMIN = "admin"
            SUPERUSER = "admin"
            USER = "user"

        class Config(DotEnvConfig):
            role: Role = Field()

        config = Config.load_from_dict({"ROLE": "SUPERUSER"})
        assert config.role == Role.ADMIN
        assert config.role.value == "admin"


class TestEnumFloatValues:
    """Test Enum with float values."""

    def test_float_value_by_value(self) -> None:
        class Temp(Enum):
            HOT = 100.5
            COLD = -0.5

        class Config(DotEnvConfig):
            temp: Temp = Field()

        config = Config.load_from_dict({"TEMP": "100.5"})
        assert config.temp == Temp.HOT

    def test_float_value_by_name(self) -> None:
        class Temp(Enum):
            HOT = 100.5
            COLD = -0.5

        class Config(DotEnvConfig):
            temp: Temp = Field()

        config = Config.load_from_dict({"TEMP": "COLD"})
        assert config.temp == Temp.COLD
        assert config.temp.value == -0.5


class TestEnumSpacesInValues:
    """Test Enum with spaces in values."""

    def test_spaces_in_value(self) -> None:
        class LogLevel(Enum):
            DEBUG = "debug mode"
            INFO = "info mode"

        class Config(DotEnvConfig):
            level: LogLevel = Field()

        config = Config.load_from_dict({"LEVEL": "debug mode"})
        assert config.level == LogLevel.DEBUG

    def test_spaces_by_name(self) -> None:
        class LogLevel(Enum):
            DEBUG = "debug mode"
            INFO = "info mode"

        class Config(DotEnvConfig):
            level: LogLevel = Field()

        config = Config.load_from_dict({"LEVEL": "INFO"})
        assert config.level == LogLevel.INFO


class _Status(Enum):
    PENDING = "pending"
    ACTIVE = "active"


class _Color(IntEnum):
    RED = 1
    GREEN = 2
    BLUE = 3


class _OptionalStatusConfig(DotEnvConfig):
    value: _Status | None = Field()


class _OptionalColorConfig(DotEnvConfig):
    value: _Color | None = Field()


class TestEnumDefaultAndOptional:
    """Test Enum with defaults and optional types."""

    def test_enum_default(self) -> None:
        class Status(Enum):
            PENDING = "pending"
            ACTIVE = "active"

        class Config(DotEnvConfig):
            status: Status = Field(default=Status.PENDING)

        config = Config.load_from_dict({})
        assert config.status == Status.PENDING

    def test_enum_default_applies_to_empty_string(self) -> None:
        """An empty external value matches no member, so the Enum default applies."""

        class Status(Enum):
            PENDING = "pending"
            ACTIVE = "active"

        class Config(DotEnvConfig):
            status: Status = Field(default=Status.PENDING)

        assert Config.load_from_dict({"STATUS": ""}).status is Status.PENDING

    def test_enum_default_applies_to_whitespace_only_string(self) -> None:
        """A whitespace-only value matches no member, so the Enum default applies."""

        class Status(Enum):
            PENDING = "pending"
            ACTIVE = "active"

        class Config(DotEnvConfig):
            status: Status = Field(default=Status.PENDING)

        assert Config.load_from_dict({"STATUS": "   "}).status is Status.PENDING

    @pytest.mark.parametrize("raw", ["", "   "], ids=["empty", "whitespace_only"])
    def test_enum_blank_value_rejected_when_required(self, raw: str) -> None:
        """A required Enum keeps rejecting a blank value."""

        class Config(DotEnvConfig):
            status: _Status = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"STATUS": raw})

        assert exc_info.value.value == raw

    def test_enum_member_with_empty_value_wins_over_blank_rejection(self) -> None:
        """An Enum member that declares '' is matched before the blank rejection."""

        class Prefix(Enum):
            NONE = ""
            V1 = "v1"

        class Config(DotEnvConfig):
            prefix: Prefix = Field(default=Prefix.V1)

        assert Config.load_from_dict({"PREFIX": ""}).prefix is Prefix.NONE

    @pytest.mark.parametrize("raw", ["   ", "\t\n"], ids=["spaces", "tabs_newline"])
    def test_enum_member_with_whitespace_value_wins_over_default(self, raw: str) -> None:
        """A whitespace-only member value stays reachable with stripping off."""

        class Spacing(Enum):
            SPACES = "   "
            TABS = "\t\n"
            WORD = "word"

        class Config(DotEnvConfig):
            spacing: Spacing = Field(default=Spacing.WORD)

        assert Config.load_from_dict({"SPACING": raw}).spacing.value == raw

    @pytest.mark.parametrize("strip_strings", [False, True], ids=["strip_off", "strip_on"])
    @pytest.mark.parametrize("raw", ["", "   "], ids=["empty", "whitespace_only"])
    def test_str_enum_default_applies_to_blank_value(self, raw: str, strip_strings: bool) -> None:
        """A StrEnum default applies once stripping leaves nothing to match."""
        strip_default = strip_strings

        class Region(StrEnum):
            US = "us"
            EU = "eu"

        class Config(DotEnvConfig):
            strip_strings: bool = strip_default
            region: Region = Field(default=Region.US)

        assert Config.load_from_dict({"REGION": raw}).region is Region.US

    def test_optional_enum_none(self) -> None:
        class Status(Enum):
            PENDING = "pending"
            ACTIVE = "active"

        class Config(DotEnvConfig):
            status: Status | None = Field()

        config = Config.load_from_dict({})
        assert config.status is None

    def test_optional_enum_with_value(self) -> None:
        class Status(Enum):
            PENDING = "pending"
            ACTIVE = "active"

        class Config(DotEnvConfig):
            status: Status | None = Field()

        config = Config.load_from_dict({"STATUS": "active"})
        assert config.status == Status.ACTIVE

    @pytest.mark.parametrize(
        "config_cls",
        [_OptionalStatusConfig, _OptionalColorConfig],
        ids=["optional_enum", "optional_int_enum"],
    )
    def test_optional_enum_empty_is_none_and_whitespace_raises(
        self,
        config_cls: type[_OptionalStatusConfig] | type[_OptionalColorConfig],
    ) -> None:
        """Optional Enum and IntEnum treat empty strings as None and reject whitespace."""
        assert config_cls.load_from_dict({"VALUE": ""}).value is None

        with pytest.raises(TypeCoercionError) as exc_info:
            config_cls.load_from_dict({"VALUE": "   "})

        assert exc_info.value.value == "   "
