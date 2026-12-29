"""Tests for the Field(strip=...) string-processing option and strip_strings."""

import re
from datetime import date, datetime
from enum import Enum, StrEnum
from typing import Literal, Optional
from uuid import UUID

import pytest

from dotenvmodel import DotEnvConfig, Field, HttpUrl, SecretStr, TypeCoercionError
from dotenvmodel.fields import FieldInfo

_UUID = UUID("12345678-1234-5678-1234-567812345678")


class _PlainShade(Enum):
    RED = "red"


class TestStripBasicModes:
    """Test strip=True / strip=False / inherited default."""

    def test_no_strip_by_default(self) -> None:
        """Values are not stripped unless requested."""

        class Config(DotEnvConfig):
            name: str = Field()

        config = Config.load_from_dict({"NAME": "  hello  "})
        assert config.name == "  hello  "

    def test_strip_true(self) -> None:
        """strip=True strips leading/trailing whitespace."""

        class Config(DotEnvConfig):
            name: str = Field(strip=True)

        config = Config.load_from_dict({"NAME": "  hello  "})
        assert config.name == "hello"

    def test_strip_true_whitespace_variants(self) -> None:
        """strip=True handles tabs, carriage returns, and newlines."""

        class Config(DotEnvConfig):
            name: str = Field(strip=True)

        config = Config.load_from_dict({"NAME": "\t\r\n hello \r\n\t"})
        assert config.name == "hello"

    def test_strip_false_explicit(self) -> None:
        """strip=False preserves whitespace."""

        class Config(DotEnvConfig):
            name: str = Field(strip=False)

        config = Config.load_from_dict({"NAME": "  hello  "})
        assert config.name == "  hello  "

    def test_strip_only_strips_ends(self) -> None:
        """Interior whitespace is preserved by strip=True."""

        class Config(DotEnvConfig):
            name: str = Field(strip=True)

        config = Config.load_from_dict({"NAME": "  hello world  "})
        assert config.name == "hello world"


class TestStripClassLevelDefault:
    """Test the strip_strings class attribute and per-field overrides."""

    def test_class_level_default_on(self) -> None:
        """strip_strings=True strips fields that don't set strip."""

        class Config(DotEnvConfig):
            strip_strings = True

            name: str = Field()

        config = Config.load_from_dict({"NAME": "  hello  "})
        assert config.name == "hello"

    def test_class_level_default_off(self) -> None:
        """strip_strings=False (the default) leaves values untouched."""

        class Config(DotEnvConfig):
            strip_strings = False

            name: str = Field()

        config = Config.load_from_dict({"NAME": "  hello  "})
        assert config.name == "  hello  "

    def test_field_override_beats_class_true(self) -> None:
        """Field(strip=False) wins over strip_strings=True."""

        class Config(DotEnvConfig):
            strip_strings = True

            name: str = Field(strip=False)
            other: str = Field()

        config = Config.load_from_dict({"NAME": "  keep  ", "OTHER": "  strip  "})
        assert config.name == "  keep  "
        assert config.other == "strip"

    def test_field_override_beats_class_false(self) -> None:
        """Field(strip=True) wins over the default strip_strings=False."""

        class Config(DotEnvConfig):
            name: str = Field(strip=True)
            other: str = Field()

        config = Config.load_from_dict({"NAME": "  strip  ", "OTHER": "  keep  "})
        assert config.name == "strip"
        assert config.other == "  keep  "

    def test_strip_strings_inherited_by_subclass(self) -> None:
        """strip_strings propagates through normal class inheritance."""

        class Base(DotEnvConfig):
            strip_strings = True

        class Child(Base):
            name: str = Field()

        config = Child.load_from_dict({"NAME": "  hello  "})
        assert config.name == "hello"

    def test_strip_strings_not_discovered_as_field(self) -> None:
        """The metaclass must not treat strip_strings as a config field."""

        class Config(DotEnvConfig):
            strip_strings = True

            name: str = Field()

        assert "strip_strings" not in Config.get_fields()
        assert "name" in Config.get_fields()
        # Class attribute remains readable
        assert Config.strip_strings is True

    def test_strip_strings_default_is_false(self) -> None:
        """DotEnvConfig itself defaults strip_strings to False."""
        assert DotEnvConfig.strip_strings is False


class TestStripNestedSections:
    """A nested section inherits the enclosing section's strip_strings."""

    def test_parent_setting_reaches_nested_fields(self) -> None:
        """strip_strings=True on the root strips a nested section's raw values."""

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            name: str = Field()

        class Outer(DotEnvConfig):
            strip_strings = True
            inner: Inner = Field()

        assert Outer.load_from_dict({"INNER_NAME": "  x  "}).inner.name == "x"

    def test_nested_declaration_overrides_parent_true(self) -> None:
        """A nested class declaring strip_strings=False keeps the padding."""

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            strip_strings = False
            name: str = Field()

        class Outer(DotEnvConfig):
            strip_strings = True
            inner: Inner = Field()

        assert Outer.load_from_dict({"INNER_NAME": "  x  "}).inner.name == "  x  "

    def test_nested_declaration_overrides_parent_false(self) -> None:
        """A nested class declaring strip_strings=True strips under a default parent."""

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            strip_strings = True
            name: str = Field()

        class Outer(DotEnvConfig):
            inner: Inner = Field()

        assert Outer.load_from_dict({"INNER_NAME": "  x  "}).inner.name == "x"

    def test_parent_setting_reaches_three_levels(self) -> None:
        """The policy propagates through every nesting level that stays silent."""

        class Leaf(DotEnvConfig):
            env_prefix = "LEAF_"
            name: str = Field()

        class Middle(DotEnvConfig):
            env_prefix = "MID_"
            leaf: Leaf = Field()

        class Root(DotEnvConfig):
            strip_strings = True
            middle: Middle = Field()

        config = Root.load_from_dict({"LEAF_NAME": "  x  "})

        assert config.middle.leaf.name == "x"

    def test_mid_level_declaration_wins_for_the_levels_below_it(self) -> None:
        """An intermediate override becomes the inherited value for its own children."""

        class Leaf(DotEnvConfig):
            env_prefix = "LEAF_"
            name: str = Field()

        class Middle(DotEnvConfig):
            env_prefix = "MID_"
            strip_strings = False
            leaf: Leaf = Field()

        class Root(DotEnvConfig):
            strip_strings = True
            middle: Middle = Field()

        config = Root.load_from_dict({"LEAF_NAME": "  x  "})

        assert config.middle.leaf.name == "  x  "

    def test_inherited_policy_still_yields_to_a_field_pin(self) -> None:
        """Field(strip=False) opts one field out of the inherited policy."""

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            stripped: str = Field()
            pinned: str = Field(strip=False)

        class Outer(DotEnvConfig):
            strip_strings = True
            inner: Inner = Field()

        config = Outer.load_from_dict({"INNER_STRIPPED": "  x  ", "INNER_PINNED": "  x  "})

        assert config.inner.stripped == "x"
        assert config.inner.pinned == "  x  "

    def test_sibling_sections_resolve_independently(self) -> None:
        """One section's override leaves its sibling on the inherited policy."""

        class Inheriting(DotEnvConfig):
            env_prefix = "INH_"
            name: str = Field()

        class Overriding(DotEnvConfig):
            env_prefix = "OVR_"
            strip_strings = False
            name: str = Field()

        class Outer(DotEnvConfig):
            strip_strings = True
            inheriting: Inheriting = Field()
            overriding: Overriding = Field()

        config = Outer.load_from_dict({"INH_NAME": "  x  ", "OVR_NAME": "  x  "})

        assert config.inheriting.name == "x"
        assert config.overriding.name == "  x  "

    def test_inherited_policy_yields_to_a_declared_member(self) -> None:
        """An inherited strip_strings does not rewrite a member the section declares verbatim."""

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            mode: Literal["   ", "fast"] = Field(default="fast")

        class Outer(DotEnvConfig):
            strip_strings = True
            inner: Inner = Field()

        assert Outer.load_from_dict({"INNER_MODE": "   "}).inner.mode == "   "

    def test_intermediate_mixin_declaration_overrides_the_parent(self) -> None:
        """A mixin shared by a section counts as that section's own declaration."""

        class NoStrippingMixin:
            strip_strings = False

        class Inner(NoStrippingMixin, DotEnvConfig):
            env_prefix = "INNER_"
            name: str = Field()

        class Outer(DotEnvConfig):
            strip_strings = True
            inner: Inner = Field()

        assert Outer.load_from_dict({"INNER_NAME": "  x  "}).inner.name == "  x  "

    def test_standalone_load_ignores_the_parent_it_is_nested_in(self) -> None:
        """Loading the child directly uses its own declaration, not the parent's."""

        class Inner(DotEnvConfig):
            name: str = Field()

        class Outer(DotEnvConfig):
            strip_strings = True
            inner: Inner = Field(default_factory=Inner)

        assert Inner.load_from_dict({"NAME": "  x  "}).name == "  x  "
        assert Outer.load_from_dict({"NAME": "  x  "}).inner.name == "x"


class TestStripCharSetForm:
    """Test strip=<str> char-set semantics."""

    def test_strip_char_set(self) -> None:
        """strip=<chars> uses str.strip(chars) semantics."""

        class Config(DotEnvConfig):
            tag: str = Field(strip=",'\"")

        config = Config.load_from_dict({"TAG": "\",'hello',\""})
        assert config.tag == "hello"

    def test_strip_char_set_preserves_interior(self) -> None:
        """Char-set stripping only affects the ends."""

        class Config(DotEnvConfig):
            tag: str = Field(strip=",")

        config = Config.load_from_dict({"TAG": ",a,b,"})
        assert config.tag == "a,b"

    def test_strip_char_set_not_whitespace(self) -> None:
        """Char-set form does not strip whitespace unless included."""

        class Config(DotEnvConfig):
            tag: str = Field(strip=",")

        config = Config.load_from_dict({"TAG": ", hello ,"})
        assert config.tag == " hello "


class TestStripPatternForm:
    """Test strip=<re.Pattern> semantics."""

    def test_strip_pattern_ends(self) -> None:
        """A compiled pattern removes every match."""

        class Config(DotEnvConfig):
            key: str = Field(strip=re.compile(r"^['\"]+|['\"]+$"))

        config = Config.load_from_dict({"KEY": "\"'hello'\""})
        assert config.key == "hello"

    def test_strip_pattern_anywhere(self) -> None:
        """Pattern matches anywhere in the string are removed, not just ends."""

        class Config(DotEnvConfig):
            key: str = Field(strip=re.compile(r"\s+"))

        config = Config.load_from_dict({"KEY": " a b c "})
        assert config.key == "abc"


class TestStripOnStringLikeTypes:
    """Test strip on SecretStr, Optional, and str-subclass fields."""

    def test_strip_secret_str(self) -> None:
        """strip applies to SecretStr fields before wrapping."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(strip=True)

        config = Config.load_from_dict({"API_KEY": "  s3cr3t  "})
        assert config.api_key.get_secret_value() == "s3cr3t"

    def test_strip_optional_secret_str(self) -> None:
        """strip applies to Optional[SecretStr] fields."""

        class Config(DotEnvConfig):
            api_key: SecretStr | None = Field(default=None, strip=True)

        config = Config.load_from_dict({"API_KEY": "  s3cr3t  "})
        assert config.api_key is not None
        assert config.api_key.get_secret_value() == "s3cr3t"

    def test_strip_optional_str_whitespace_only_becomes_none(self) -> None:
        """Optional[str] + whitespace-only value strips to '' which maps to None."""

        class Config(DotEnvConfig):
            name: str | None = Field(default=None, strip=True)

        config = Config.load_from_dict({"NAME": " \t\r\n "})
        assert config.name is None

    def test_strip_optional_secretstr_whitespace_only_becomes_none(self) -> None:
        """Optional[SecretStr] + whitespace-only strips to '' -> None, not SecretStr('')."""

        class Config(DotEnvConfig):
            api_key: SecretStr | None = Field(default=None, strip=True)

        config = Config.load_from_dict({"API_KEY": "   "})
        assert config.api_key is None

    def test_strip_plain_str_whitespace_only_preserved(self) -> None:
        """Plain str keeps the stripped empty string as a real value."""

        class Config(DotEnvConfig):
            name: str = Field(strip=True)

        config = Config.load_from_dict({"NAME": "   "})
        assert config.name == ""

    def test_strip_dsn_str_subclass(self) -> None:
        """strip applies to str subclasses like HttpUrl."""

        class Config(DotEnvConfig):
            url: HttpUrl = Field(strip=True)

        config = Config.load_from_dict({"URL": "  https://example.com/path  "})
        assert config.url == "https://example.com/path"

    def test_strip_not_applied_to_non_string_fields(self) -> None:
        """strip_strings=True does not break non-string fields."""

        class Config(DotEnvConfig):
            strip_strings = True

            port: int = Field()
            hosts: list[str] = Field()

        config = Config.load_from_dict({"PORT": "8000", "HOSTS": "a, b"})
        assert config.port == 8000
        # Collection items self-strip as before
        assert config.hosts == ["a", "b"]


class TestStripOnDisjointLiteralUnions:
    """``strip`` follows the union arm a value can reach, never a declared member."""

    def test_a_declared_whitespace_member_is_never_rewritten(self) -> None:
        class Config(DotEnvConfig):
            value: int | Literal["   "] = Field(strip=True)

        assert Config.load_from_dict({"VALUE": "   "}).value == "   "

    def test_a_padded_literal_member_strips_to_the_declared_member(self) -> None:
        class Config(DotEnvConfig):
            value: int | Literal["auto"] = Field(strip=True)

        assert Config.load_from_dict({"VALUE": "  auto  "}).value == "auto"

    def test_class_level_strip_reaches_a_union_literal_member(self) -> None:
        class Config(DotEnvConfig):
            strip_strings = True
            value: int | Literal["auto"] = Field()

        assert Config.load_from_dict({"VALUE": "  auto  "}).value == "auto"

    def test_a_padded_literal_member_strips_case_insensitively(self) -> None:
        class Config(DotEnvConfig):
            value: int | Literal["auto"] = Field(strip=True, case_sensitive=False)

        assert Config.load_from_dict({"VALUE": "  AUTO  "}).value == "auto"

    @pytest.mark.parametrize(
        ("strip_mode", "raw"),
        [
            pytest.param(",", ",auto,", id="character-set"),
            pytest.param(re.compile(r"\s+"), " a u t o ", id="pattern"),
        ],
    )
    def test_non_boolean_strip_modes_select_a_literal_member(
        self, strip_mode: bool | str | re.Pattern[str], raw: str
    ) -> None:
        class Config(DotEnvConfig):
            value: int | Literal["auto"] = Field(strip=strip_mode)

        assert Config.load_from_dict({"VALUE": raw}).value == "auto"

    def test_a_verbatim_enum_member_is_never_rewritten(self) -> None:
        class Mode(StrEnum):
            PADDED = "  red  "

        class Config(DotEnvConfig):
            value: int | Literal[Mode.PADDED] = Field(strip=True)

        assert Config.load_from_dict({"VALUE": "  red  "}).value is Mode.PADDED

    def test_a_case_sensitive_union_does_not_match_a_recased_member(self) -> None:
        class Config(DotEnvConfig):
            value: int | Literal["auto"] = Field(strip=True)

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"VALUE": "  AUTO  "})

    def test_strip_disabled_leaves_a_padded_member_unmatched(self) -> None:
        class Config(DotEnvConfig):
            value: int | Literal["auto"] = Field(strip=False)

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"VALUE": "  auto  "})

    def test_a_date_scalar_arm_receives_the_stripped_value(self) -> None:
        class Config(DotEnvConfig):
            value: date | Literal["never"] = Field(strip=True)

        assert Config.load_from_dict({"VALUE": " 2025-01-15 "}).value == date(2025, 1, 15)
        assert Config.load_from_dict({"VALUE": "  never  "}).value == "never"

    def test_a_strenum_scalar_arm_receives_the_stripped_value(self) -> None:
        class Mode(StrEnum):
            RED = "red"

        class Config(DotEnvConfig):
            value: Mode | Literal["auto"] = Field(strip=True)

        assert Config.load_from_dict({"VALUE": " red "}).value is Mode.RED

    def test_a_str_mixing_enum_scalar_arm_receives_the_stripped_value(self) -> None:
        class Shade(str, Enum):  # noqa: UP042 - the pre-StrEnum mixin matches members differently
            RED = "red"

        class Config(DotEnvConfig):
            value: Shade | Literal["auto"] = Field(strip=True)

        assert Config.load_from_dict({"VALUE": " red "}).value is Shade.RED

    @pytest.mark.parametrize(
        ("field_type", "raw"),
        [
            pytest.param(datetime | Literal["never"], " 2025-01-15T00:00:00 ", id="datetime"),
            pytest.param(UUID | Literal["auto"], f" {_UUID} ", id="uuid"),
            pytest.param(_PlainShade | Literal["auto"], " red ", id="plain-enum"),
        ],
    )
    def test_every_other_scalar_arm_receives_the_untouched_value(
        self, field_type: object, raw: str
    ) -> None:
        class Config(DotEnvConfig):
            value: field_type = Field(strip=True)  # type: ignore[valid-type]  # ty: ignore[invalid-type-form]

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"VALUE": raw})


@pytest.mark.parametrize(
    "field_type",
    [
        pytest.param(str | None, id="pipe-none"),
        # Deliberately uses typing.Optional to exercise the typing.Union code
        # path in unwrap_optional (UP045 would modernize this away and defeat
        # the mutation pin — see test class docstring).
        pytest.param(Optional[str], id="typing-optional"),  # noqa: UP045
    ],
)
class TestStripOnBothUnionSpellings:
    """Both ``Optional[str]`` (typing.Union) and ``str | None`` support strip.

    A mutation removing ``origin is Union`` from ``unwrap_optional`` would break
    the ``typing.Optional`` spelling while leaving ``str | None`` intact,
    escaping the rest of the suite (which only uses ``str | None``). This
    parametrized pin covers both Union spellings so either branch regresses.
    """

    def test_strip_applies(self, field_type: object) -> None:
        class Config(DotEnvConfig):
            name: field_type = Field(default=None, strip=True)  # type: ignore[valid-type]  # ty: ignore[invalid-type-form]

        config = Config.load_from_dict({"NAME": "  hello  "})
        assert config.name == "hello"

    def test_whitespace_only_becomes_none(self, field_type: object) -> None:
        class Config(DotEnvConfig):
            name: field_type = Field(default=None, strip=True)  # type: ignore[valid-type]  # ty: ignore[invalid-type-form]

        config = Config.load_from_dict({"NAME": "   "})
        assert config.name is None


class TestStripInteractionWithPipeline:
    """Test strip ordering relative to coercion and validation."""

    def test_strip_before_validation_min_length(self) -> None:
        """min_length sees the stripped length."""

        from dotenvmodel import ConstraintViolationError

        class Config(DotEnvConfig):
            code: str = Field(strip=True, min_length=3)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"CODE": "  ab  "})
        assert exc_info.value.constraint == "min_length=3"

    def test_strip_runs_with_validate_false(self) -> None:
        """Stripping is value processing, not validation: it runs even with validate=False."""

        class Config(DotEnvConfig):
            name: str = Field(strip=True, min_length=100)

        config = Config.load_from_dict({"NAME": "  hi  "}, validate=False)
        assert config.name == "hi"


class TestStripOrderingPins:
    """Pin that strip runs before other constraints/lookups on the raw value."""

    def test_strip_runs_before_starts_with(self) -> None:
        """strip=True then starts_with: '  sk-abc  ' passes starts_with='sk-'."""

        class Config(DotEnvConfig):
            key: str = Field(strip=True, starts_with="sk-")

        config = Config.load_from_dict({"KEY": "  sk-abc  "})
        assert config.key == "sk-abc"

    def test_strip_runs_before_choices(self) -> None:
        """strip=True then choices: '  dev  ' passes choices=['dev','prod']."""

        class Config(DotEnvConfig):
            env: str = Field(strip=True, choices=["dev", "prod"])

        config = Config.load_from_dict({"ENV": "  dev  "})
        assert config.env == "dev"

    def test_strip_applies_on_alias_field(self) -> None:
        """strip applies to the raw value read via an alias."""

        class Config(DotEnvConfig):
            name: str = Field(alias="MY_ALIAS", strip=True)

        config = Config.load_from_dict({"MY_ALIAS": "  x  "})
        assert config.name == "x"


class TestStripCheapPins:
    """One-assertion pins for strip edge behaviors."""

    def test_two_level_inheritance_with_mid_chain_override(self) -> None:
        """Base True -> Mid False -> Leaf preserves padding; sibling Leaf2(Base) strips."""

        class Base(DotEnvConfig):
            strip_strings = True

        class Mid(Base):
            strip_strings = False

        class Leaf(Mid):
            name: str = Field()

        class Leaf2(Base):
            name: str = Field()

        assert Leaf.load_from_dict({"NAME": "  x  "}).name == "  x  "
        assert Leaf2.load_from_dict({"NAME": "  x  "}).name == "x"

    def test_default_not_stripped(self) -> None:
        """Defaults aren't raw env strings; strip is a raw-string-before-coercion op."""

        class Config(DotEnvConfig):
            name: str = Field(default="  padded  ", strip=True)

        assert Config.load_from_dict({}).name == "  padded  "


class TestStripFieldInfoValidation:
    """Test FieldInfo constructor validation of the strip mode."""

    def test_strip_empty_string_raises(self) -> None:
        """strip='' is rejected (use True for whitespace stripping)."""
        with pytest.raises(ValueError) as exc_info:
            Field(strip="")

        assert "strip" in str(exc_info.value)
        assert "non-empty" in str(exc_info.value)

    def test_strip_invalid_type_raises(self) -> None:
        """strip must be bool, str, re.Pattern, or None."""
        with pytest.raises(TypeError) as exc_info:
            Field(strip=123)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert "strip" in str(exc_info.value)

    def test_strip_list_form_raises(self) -> None:
        """The list form is deliberately unsupported."""
        with pytest.raises(TypeError) as exc_info:
            Field(strip=[","])  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert "strip" in str(exc_info.value)

    def test_strip_valid_modes_accepted(self) -> None:
        """All documented strip modes are accepted and stored."""
        pattern = re.compile(r"\s+")

        assert Field(strip=True).strip is True
        assert Field(strip=False).strip is False
        assert Field(strip=None).strip is None
        assert Field(strip=",").strip == ","
        assert Field(strip=pattern).strip is pattern

    def test_strip_mode_stored_on_field_info(self) -> None:
        """FieldInfo stores the raw strip mode."""
        pattern = re.compile(r"\s+")
        assert FieldInfo(strip=True).strip is True
        assert FieldInfo(strip=False).strip is False
        assert FieldInfo(strip=None).strip is None
        assert FieldInfo(strip=",").strip == ","
        assert FieldInfo(strip=pattern).strip is pattern

    def test_strip_bytes_pattern_raises_type_error(self) -> None:
        """A re.Pattern with a bytes pattern is rejected at construction.

        A bytes pattern would fail cryptically at load with "cannot use a bytes
        pattern on a string-like object"; reject it early at Field construction.
        """
        with pytest.raises(TypeError) as exc_info:
            Field(strip=re.compile(rb"\s+"))  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert "strip" in str(exc_info.value)
        assert "bytes" in str(exc_info.value).lower()

    def test_strip_str_pattern_accepted(self) -> None:
        """A re.Pattern with a str pattern is accepted (regression guard)."""
        pattern = re.compile(r"\s+")

        stored = Field(strip=pattern).strip
        assert isinstance(stored, re.Pattern)
        assert stored is pattern


class TestStripStringsClassLevelValidation:
    """Test that non-bool strip_strings values are rejected at class definition time."""

    def test_strip_strings_string_rejected(self) -> None:
        """strip_strings='true' is rejected at class definition, not load time."""

        with pytest.raises(TypeError) as exc_info:

            class Config(DotEnvConfig):
                strip_strings: str = "true"  # pyright: ignore[reportIncompatibleVariableOverride]  # ty: ignore[incompatible-attribute-override]
                name: str = Field()

        assert "strip_strings" in str(exc_info.value)
        assert "bool" in str(exc_info.value).lower()

    def test_strip_strings_int_rejected(self) -> None:
        """strip_strings=1 is rejected at class definition, not load time."""

        with pytest.raises(TypeError) as exc_info:

            class Config(DotEnvConfig):
                strip_strings: int = 1  # pyright: ignore[reportIncompatibleVariableOverride]  # ty: ignore[incompatible-attribute-override]
                name: str = Field()

        assert "strip_strings" in str(exc_info.value)
        assert "bool" in str(exc_info.value).lower()

    def test_strip_strings_non_bool_with_only_int_field_rejected(self) -> None:
        """Non-bool strip_strings is rejected even with no string-like fields.

        The eager metaclass check catches the bad value at class-definition
        time regardless of field types — the previous lazy check only fired
        when a string-like field was processed, so a class with only an int
        field silently accepted the bad value.
        """

        with pytest.raises(TypeError) as exc_info:

            class Config(DotEnvConfig):
                strip_strings: str = "true"  # pyright: ignore[reportIncompatibleVariableOverride]  # ty: ignore[incompatible-attribute-override]
                port: int = Field()

        assert "strip_strings" in str(exc_info.value)
        assert "bool" in str(exc_info.value).lower()

    def test_strip_strings_bool_true_accepted(self) -> None:
        """A proper bool True is accepted (regression guard)."""

        class Config(DotEnvConfig):
            strip_strings = True
            name: str = Field()

        config = Config.load_from_dict({"NAME": "  hello  "})
        assert config.name == "hello"

    def test_strip_strings_bool_false_accepted(self) -> None:
        """A proper bool False is accepted (regression guard)."""

        class Config(DotEnvConfig):
            strip_strings = False
            name: str = Field()

        config = Config.load_from_dict({"NAME": "  hello  "})
        assert config.name == "  hello  "


class TestStripOnLiteralAllStr:
    """Test strip on Literal[...] fields where all args are str."""

    def test_literal_all_str_strips_before_coercion(self) -> None:
        """Literal['dev','prod'] with strip_strings=True strips '  dev  ' -> 'dev'."""

        class Config(DotEnvConfig):
            strip_strings = True
            env: Literal["dev", "prod"] = Field(default="dev")

        config = Config.load_from_dict({"ENV": "  dev  "})
        assert config.env == "dev"

    def test_literal_all_str_without_strip_fails(self) -> None:
        """Without stripping, '  dev  ' fails Literal['dev','prod'] coercion."""

        from dotenvmodel import TypeCoercionError

        class Config(DotEnvConfig):
            env: Literal["dev", "prod"] = Field(default="dev")

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"ENV": "  dev  "})

    def test_literal_with_non_str_arg_not_string_like(self) -> None:
        """Literal['dev', 1] is not string-like (not all args are str)."""

        class Config(DotEnvConfig):
            strip_strings = True
            env: Literal["dev", 1] = Field(default="dev")

        # Strip should NOT be applied; '  dev  ' fails Literal coercion
        from dotenvmodel import TypeCoercionError

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"ENV": "  dev  "})

    def test_split_str_enum_literals_strip_like_the_combined_declaration(self) -> None:
        class Mode(StrEnum):
            RED = "red"
            BLUE = "blue"

        class Combined(DotEnvConfig):
            value: Literal[Mode.RED, Mode.BLUE] = Field(strip=True)

        class Split(DotEnvConfig):
            value: Literal[Mode.RED] | Literal[Mode.BLUE] = Field(strip=True)

        assert Combined.load_from_dict({"VALUE": " red "}).value is Mode.RED
        assert Split.load_from_dict({"VALUE": " red "}).value is Mode.RED


class TestStripYieldsToDeclaredMembers:
    """A value the declaration names verbatim is that member; strip never rewrites it."""

    def test_whitespace_only_literal_member_wins_over_class_strip(self) -> None:
        """Literal['   ', 'fast'] resolves its whitespace member under strip_strings=True."""

        class Config(DotEnvConfig):
            strip_strings = True
            mode: Literal["   ", "fast"] = Field(default="fast")

        assert Config.load_from_dict({"MODE": "   "}).mode == "   "

    def test_padded_literal_member_wins_over_field_strip(self) -> None:
        """A padded member is not normalized away by Field(strip=True)."""

        class Config(DotEnvConfig):
            mode: Literal["  dev  ", "prod"] = Field(default="prod", strip=True)

        assert Config.load_from_dict({"MODE": "  dev  "}).mode == "  dev  "

    def test_required_literal_member_wins_over_class_strip(self) -> None:
        """A required Literal resolves its whitespace member instead of rejecting it."""

        class Config(DotEnvConfig):
            strip_strings = True
            mode: Literal["   ", "fast"] = Field()

        assert Config.load_from_dict({"MODE": "   "}).mode == "   "

    def test_whitespace_only_str_enum_member_wins_over_class_strip(self) -> None:
        """A StrEnum member is matched verbatim although StrEnum is string-like."""

        class Spacing(StrEnum):
            PADDED = "   "
            WORD = "word"

        class Config(DotEnvConfig):
            strip_strings = True
            spacing: Spacing = Field(default=Spacing.WORD)

        assert Config.load_from_dict({"SPACING": "   "}).spacing is Spacing.PADDED

    def test_whitespace_only_literal_str_enum_member_wins_over_class_strip(self) -> None:
        """A StrEnum member nested in a Literal keeps its declared spelling."""

        class Spacing(StrEnum):
            PADDED = "   "
            WORD = "word"

        class Config(DotEnvConfig):
            strip_strings = True
            spacing: Literal[Spacing.PADDED, Spacing.WORD] = Field(default=Spacing.WORD)

        assert Config.load_from_dict({"SPACING": "   "}).spacing is Spacing.PADDED


class TestStripOnDateFields:
    """A date field takes its stripping from `strip` / `strip_strings` like a string.

    Temporal scalars are not string-like, so the date branch is wired
    explicitly: without it a padded date could never load, and with implicit
    stripping `Field(strip=False)` could not opt out.
    """

    def test_field_strip_true_strips_padded_date(self) -> None:
        class Config(DotEnvConfig):
            released: date = Field(strip=True)

        assert Config.load_from_dict({"RELEASED": "  2025-01-15  "}).released == date(2025, 1, 15)

    def test_class_strip_strings_strips_padded_date(self) -> None:
        class Config(DotEnvConfig):
            strip_strings = True
            released: date = Field()

        assert Config.load_from_dict({"RELEASED": "\t2025-01-15\n"}).released == date(2025, 1, 15)

    def test_field_strip_false_opts_out_of_class_stripping(self) -> None:
        from dotenvmodel import TypeCoercionError

        class Config(DotEnvConfig):
            strip_strings = True
            released: date = Field(strip=False)

        with pytest.raises(TypeCoercionError, match="Invalid date format"):
            Config.load_from_dict({"RELEASED": " 2025-01-15 "})

    def test_class_strip_strings_does_not_strip_padded_datetime(self) -> None:
        """`datetime` subclasses `date`, but `strip_strings` must not strip timestamps."""
        from datetime import datetime

        from dotenvmodel import TypeCoercionError

        class Config(DotEnvConfig):
            strip_strings = True
            created: datetime = Field()

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"CREATED": "  2025-01-15T10:30:00  "})
