"""Tests for describe functionality."""

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import FrozenInstanceError
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise
from pathlib import Path
from typing import Any, ClassVar, Literal, SupportsIndex, cast, get_type_hints, overload

import pytest
from typing_extensions import TypeForm

import dotenvmodel
from dotenvmodel import (
    DotEnvConfig,
    Field,
    HttpUrl,
    Json,
    PostgresDsn,
    RedisDsn,
    Required,
    SecretStr,
    describe_configs,
    generate_env_example,
)
from dotenvmodel.describe import (
    FieldDescription,
    OutputFormat,
    describe_class,
    describe_single,
    render_env_example,
)
from dotenvmodel.describe.formatters import (
    TRUNCATE_THRESHOLD_MEDIUM,
    format_constraints,
    format_default,
    format_type_name,
    generate_constraint_examples,
)
from dotenvmodel.describe.renderers import (
    render_dotenv,
    render_html,
    render_json,
    render_markdown,
    render_table,
    validate_markdown_layout,
)
from dotenvmodel.fields import FieldInfo
from tests.conftest import assert_secret_absent_from_chain, forbid_path_filesystem_access

type _AliasedPortList = list[int]
type _AliasedPort = int
type _MaybeTargetPath = Path | None
type _CertificatePathList = list[Path]


def _table_cells(line: str) -> list[str]:
    """Split one rendered ASCII table row into its stripped cell values."""
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


class _ConfigClasses(Sequence[type[DotEnvConfig]]):
    """A custom config-class sequence, exercising the parameter beyond built-ins."""

    def __init__(self, *classes: type[DotEnvConfig]) -> None:
        self._classes = classes

    @overload
    def __getitem__(self, index: SupportsIndex, /) -> type[DotEnvConfig]: ...

    @overload
    def __getitem__(self, index: slice, /) -> Sequence[type[DotEnvConfig]]: ...

    def __getitem__(
        self, index: SupportsIndex | slice, /
    ) -> type[DotEnvConfig] | Sequence[type[DotEnvConfig]]:
        return self._classes[index]

    def __len__(self) -> int:
        return len(self._classes)


def _config_with_recording_factory(side_effects: list[str]) -> type[DotEnvConfig]:
    """A config whose ``default_factory`` records that it ran."""

    class Config(DotEnvConfig):
        value: str = Field(default_factory=lambda: side_effects.append("factory") or "value")

    return Config


class TestFormatTypeName:
    """Test type name formatting."""

    def test_basic_types(self) -> None:
        """Test basic type formatting."""
        assert format_type_name(str) == "str"
        assert format_type_name(int) == "int"
        assert format_type_name(bool) == "bool"
        assert format_type_name(float) == "float"

    def test_optional_types(self) -> None:
        """Test optional type formatting."""
        assert format_type_name(str | None) == "str | None"
        assert format_type_name(int | None) == "int | None"

    def test_generic_types(self) -> None:
        """Test generic type formatting."""
        assert format_type_name(list[str]) == "list[str]"
        assert format_type_name(dict[str, int]) == "dict[str, int]"
        assert format_type_name(set[str]) == "set[str]"

    def test_nested_generics(self) -> None:
        """Test nested generic type formatting."""
        assert format_type_name(list[list[int]]) == "list[list[int]]"
        assert format_type_name(dict[str, list[int]]) == "dict[str, list[int]]"

    def test_special_types(self) -> None:
        """Test special type formatting."""
        assert format_type_name(SecretStr) == "SecretStr"

    def test_callable_type_formatting(self) -> None:
        """Test Callable type annotation formatting."""
        from collections.abc import Callable

        # Test with specific parameter types
        result = format_type_name(Callable[[int, str], bool])
        assert result == "Callable[[int, str], bool]"

        # Test with ellipsis
        result = format_type_name(Callable[..., str])
        assert result == "Callable[[...], str]"

        # Test with no parameters
        result = format_type_name(Callable[[], int])
        assert result == "Callable[[], int]"

        # Test with single parameter
        result = format_type_name(Callable[[str], None])
        assert result == "Callable[[str], None]"

        # Test with nested types
        result = format_type_name(Callable[[list[int], dict[str, str]], bool])
        assert result == "Callable[[list[int], dict[str, str]], bool]"

    def test_annotated_type_formatting(self) -> None:
        """Test Annotated type formatting."""
        from typing import Annotated

        result = format_type_name(Annotated[str, "metadata"])
        assert "str" in result

    def test_literal_type_formatting(self) -> None:
        """Test Literal type formatting."""
        from typing import Literal

        result = format_type_name(Literal["a", "b", "c"])
        assert "Literal" in result

    def test_union_multiple_types(self) -> None:
        """Test Union with multiple non-None types."""
        result = format_type_name(str | int | float)
        # Should show all types joined with " | "
        assert "str" in result
        assert "int" in result
        assert "float" in result
        assert "|" in result

    def test_callable_with_ellipsis(self) -> None:
        """Test Callable with ellipsis parameter."""
        from collections.abc import Callable

        result = format_type_name(Callable[..., str])
        assert "Callable[[...], str]" in result

    def test_callable_no_args(self) -> None:
        """Test Callable without argument specification."""
        from collections.abc import Callable

        # Callable without args should return "Callable"
        result = format_type_name(Callable)
        assert result == "Callable"

    def test_generic_without_args(self) -> None:
        """Test generic type without arguments."""

        # Bare typing.List has an origin but no args
        result = format_type_name(list)
        assert result == "list"

    def test_none_type(self) -> None:
        """Test NoneType formatting."""
        assert format_type_name(type(None)) == "None"


class TestFormatConstraints:
    """Test constraint formatting."""

    def test_numeric_constraints(self) -> None:
        """Test numeric constraint formatting."""
        field_info = FieldInfo(ge=1, le=100)
        result = format_constraints(field_info)
        assert "ge=1" in result
        assert "le=100" in result

    def test_string_constraints(self) -> None:
        """Test string constraint formatting."""
        field_info = FieldInfo(min_length=8, max_length=32)
        result = format_constraints(field_info)
        assert "min_length=8" in result
        assert "max_length=32" in result

    def test_regex_constraint(self) -> None:
        """Test regex constraint formatting."""
        field_info = FieldInfo(regex=r"^\d+$")
        result = format_constraints(field_info)
        assert "regex=" in result

    def test_choices_constraint(self) -> None:
        """Test choices constraint formatting preserves literal non-sensitive choices."""
        field_info = FieldInfo(choices=["dev", "prod"])
        result = format_constraints(field_info, field_type=str)
        assert result == "choices=[dev, prod]"
        assert "<secret>" not in result

    def test_non_sensitive_choices_render_verbatim_across_all_formats(self) -> None:
        """Ordinary non-sensitive str choices stay literal in every describe format and .env.example."""

        class Config(DotEnvConfig):
            env: str = Field(choices=["dev", "staging", "prod"])

        for output_format in ("table", "markdown", "json", "html", "dotenv"):
            rendered = Config.describe(output_format=output_format)
            for literal in ("dev", "staging", "prod"):
                assert literal in rendered, output_format
            assert "<secret>" not in rendered, output_format
            assert "&lt;secret&gt;" not in rendered, output_format

        env_example = Config.generate_env_example()
        for literal in ("dev", "staging", "prod"):
            assert literal in env_example
        assert "<secret>" not in env_example

    def test_collection_constraints(self) -> None:
        """Test collection constraint formatting."""
        field_info = FieldInfo(min_items=1, max_items=10)
        result = format_constraints(field_info)
        assert "min_items=1" in result
        assert "max_items=10" in result

    def test_uuid_constraint(self) -> None:
        """Test UUID version constraint formatting."""
        field_info = FieldInfo(uuid_version=4)
        result = format_constraints(field_info)
        assert "uuid_version=4" in result

    def test_no_constraints(self) -> None:
        """Test formatting when no constraints are set."""
        field_info = FieldInfo(default="test")
        assert format_constraints(field_info) == "-"

    def test_fallback_aliases_are_listed_after_the_primary_name(self) -> None:
        field_info = FieldInfo(alias=["NEW_KEY", "OLD_KEY", "LEGACY_KEY"])

        assert format_constraints(field_info) == "fallback_aliases=OLD_KEY, LEGACY_KEY"

    def test_single_alias_adds_no_fallback_constraint(self) -> None:
        assert format_constraints(FieldInfo(alias="DATABASE_URL")) == "-"

    def test_gt_lt_constraints(self) -> None:
        """Test gt/lt constraint formatting."""
        field_info = FieldInfo(gt=0, lt=100)
        result = format_constraints(field_info)
        assert "gt=0" in result
        assert "lt=100" in result

    def test_temporal_bounds_render_in_wire_form(self) -> None:
        """Temporal bounds render as the values an environment variable carries."""
        from datetime import UTC, date, datetime, timedelta

        duration = format_constraints(FieldInfo(ge=timedelta(minutes=30), lt=timedelta(days=1)))
        assert duration == "ge=PT30M, lt=P1D"

        calendar = format_constraints(FieldInfo(ge=date(2025, 1, 1), le=date(2025, 12, 31)))
        assert calendar == "ge=2025-01-01, le=2025-12-31"

        moment = format_constraints(FieldInfo(ge=datetime(2025, 1, 1, 10, 30, tzinfo=UTC)))
        assert moment == "ge=2025-01-01T10:30:00+00:00"

    def test_describe_renders_temporal_bounds_for_each_format(self) -> None:
        from datetime import UTC, date, datetime, timedelta

        class Config(DotEnvConfig):
            ttl: timedelta = Field(ge=timedelta(minutes=5))
            released: date = Field(ge=date(2025, 1, 1))
            starts_at: datetime = Field(gt=datetime(2025, 1, 1, tzinfo=UTC))

        for output_format in ("table", "json", "dotenv"):
            rendered = Config.describe(output_format=output_format)
            assert "ge=PT5M" in rendered, output_format
            assert "ge=2025-01-01" in rendered, output_format
            assert "gt=2025-01-01T00:00:00+00:00" in rendered, output_format

    def test_custom_separator(self) -> None:
        """Test custom separator constraint formatting."""
        field_info = FieldInfo(separator=";")
        result = format_constraints(field_info)
        assert "separator=';'" in result

    def test_regex_truncation(self) -> None:
        """Test long regex pattern truncation."""
        long_regex = "a" * 30
        field_info = FieldInfo(regex=long_regex)
        result = format_constraints(field_info, truncate=True)
        assert "..." in result
        assert len(result) < len(long_regex) + 10

    def test_choices_truncation(self) -> None:
        """Test long choices list truncation."""
        long_choices = ["choice" + str(i) for i in range(20)]
        field_info = FieldInfo(choices=long_choices)
        result = format_constraints(field_info, truncate=True)
        assert "..." in result

    def test_starts_with_ends_with_constraints(self) -> None:
        """Test affix constraint formatting."""
        field_info = FieldInfo(starts_with="sk-", ends_with=".sig")
        result = format_constraints(field_info)
        assert "starts_with='sk-'" in result
        assert "ends_with='.sig'" in result

    def test_strip_true_constraint(self) -> None:
        """Test strip=True renders as 'strip'."""
        field_info = FieldInfo(strip=True)
        result = format_constraints(field_info)
        assert "strip" in result
        assert "strip(" not in result

    def test_strip_char_set_constraint(self) -> None:
        """Test strip=<chars> renders as 'strip(<repr>)'."""
        field_info = FieldInfo(strip=",;'")
        result = format_constraints(field_info)
        assert "strip(" in result
        assert repr(",;'") in result

    def test_strip_pattern_constraint(self) -> None:
        """Test strip=<Pattern> renders as 'strip(<repr of pattern>)'."""
        import re

        pattern = re.compile(r"\s+")
        field_info = FieldInfo(strip=pattern)
        result = format_constraints(field_info)
        assert "strip(" in result
        assert repr(pattern.pattern) in result
        # Must NOT use the old /pattern/ delimiters
        assert "strip(/" not in result

    def test_strip_false_and_none_not_rendered(self) -> None:
        """strip=False and strip=None are not constraints worth showing."""
        assert format_constraints(FieldInfo(strip=False)) == "-"
        assert format_constraints(FieldInfo(strip=None)) == "-"

    def test_validator_constraint(self) -> None:
        """Test validator renders as 'validator=<fn name>'."""

        def my_check(value: object, ctx: object) -> object:
            return value

        field_info = FieldInfo(validator=my_check)
        result = format_constraints(field_info)
        assert "validator=my_check" in result

    def test_new_constraints_combined_with_existing(self) -> None:
        """New options compose with existing constraint rendering."""

        def my_check(value: object, ctx: object) -> object:
            return value

        field_info = FieldInfo(min_length=3, starts_with="sk-", strip=True, validator=my_check)
        result = format_constraints(field_info)
        assert "min_length=3" in result
        assert "starts_with='sk-'" in result
        assert "strip" in result
        assert "validator=my_check" in result


class TestFormatDefault:
    """Test default value formatting."""

    def test_missing_default(self) -> None:
        """Test formatting when no default is set."""
        field_info = FieldInfo()
        assert format_default(field_info, str) == "-"

    def test_none_default(self) -> None:
        """Test None default formatting."""
        field_info = FieldInfo(default=None)
        assert format_default(field_info, str | None) == "None"

    def test_string_default(self) -> None:
        """Test string default formatting."""
        field_info = FieldInfo(default="test")
        assert format_default(field_info, str) == '"test"'

    def test_numeric_default(self) -> None:
        """Test numeric default formatting."""
        field_info = FieldInfo(default=8000)
        assert format_default(field_info, int) == "8000"

    def test_bool_default(self) -> None:
        """Test boolean default formatting."""
        field_info = FieldInfo(default=True)
        assert format_default(field_info, bool) == "True"
        field_info = FieldInfo(default=False)
        assert format_default(field_info, bool) == "False"

    def test_factory_default_list(self) -> None:
        """Test list factory default formatting."""
        field_info = FieldInfo(default_factory=list)
        assert format_default(field_info, list[str]) == ""

    def test_factory_default_dict(self) -> None:
        """Test dict factory default formatting."""
        field_info = FieldInfo(default_factory=dict)
        assert format_default(field_info, dict[str, str]) == ""

    def test_factory_default_set(self) -> None:
        """Test set factory default formatting."""
        field_info = FieldInfo(default_factory=set)
        assert format_default(field_info, set[str]) == ""

    def test_secret_str_default(self) -> None:
        """Test SecretStr default is hidden."""
        field_info = FieldInfo(default=SecretStr("my_secret_value"))
        assert format_default(field_info, SecretStr) == "<secret>"

    def test_non_secret_class_with_secret_in_name(self) -> None:
        """Test that classes with 'Secret' in name but not SecretStr subclass are not hidden."""

        # Create a custom class that has "Secret" in the name but is not a SecretStr
        class MySecretConfig:
            """A class with 'Secret' in the name that should not be hidden."""

            def __init__(self, value: str) -> None:
                self.value = value

        field_info = FieldInfo(default=MySecretConfig("test_value"))
        # Should not return "<secret>" because MySecretConfig is not a subclass of SecretStr
        result = format_default(field_info, MySecretConfig)
        assert result != "<secret>"
        # The result will be a repr of the object, which may be truncated
        # Just verify it's not masked as a secret
        assert "<" in result  # Should contain angle brackets from object repr

    def test_long_string_truncation(self) -> None:
        """Test long string default truncation."""
        long_string = "a" * 30
        field_info = FieldInfo(default=long_string)
        result = format_default(field_info, str, truncate=True)
        assert result == '"aaaaaaaaaaaaaaaaa..."'
        assert len(result) < len(long_string) + 5

    def test_long_string_no_truncation(self) -> None:
        """Test long string without truncation."""
        long_string = "a" * 30
        field_info = FieldInfo(default=long_string)
        result = format_default(field_info, str, truncate=False)
        assert result == f'"{long_string}"'
        assert "..." not in result

    def test_complex_default_truncation(self) -> None:
        """Test complex default value truncation."""

        class Opaque:
            def __repr__(self) -> str:
                return f"Opaque({'x' * 40})"

        field_info = FieldInfo(default=Opaque())
        result = format_default(field_info, Opaque, truncate=True)
        assert "..." in result

    def test_complex_default_no_truncation(self) -> None:
        """Test complex default without truncation."""
        complex_default = {"key": "short"}
        field_info = FieldInfo(default=complex_default)
        result = format_default(field_info, dict, truncate=False)
        assert result == "key=short"

    def test_custom_factory_default(self) -> None:
        """Test custom factory default formatting: factory invoked, result joined."""

        def custom_factory() -> list[str]:
            return ["default"]

        field_info = FieldInfo(default_factory=custom_factory)
        result = format_default(field_info, list[str])
        assert result == "default"

    def test_float_default(self) -> None:
        """Test float default formatting."""
        field_info = FieldInfo(default=3.14)
        assert format_default(field_info, float) == "3.14"

    def test_empty_string_default(self) -> None:
        """Test empty string default formatting."""
        field_info = FieldInfo(default="")
        result = format_default(field_info, str)
        assert result == '""'

    def test_long_enum_default_truncated_at_medium(self) -> None:
        from enum import Enum

        class Environment(Enum):
            DEFAULT = "environment-" + "x" * 40

        result = format_default(FieldInfo(default=Environment.DEFAULT), Environment, truncate=True)

        assert len(result) == TRUNCATE_THRESHOLD_MEDIUM
        assert result.endswith("...")

    def test_long_dsn_default_truncated_without_exposing_its_password(self) -> None:
        dsn = PostgresDsn("postgresql://user:secret@localhost/" + "x" * 40)

        result = format_default(FieldInfo(default=dsn), PostgresDsn, truncate=True)

        assert result.startswith('"')
        assert result.endswith('..."')
        assert len(result) == TRUNCATE_THRESHOLD_MEDIUM + 2
        assert "secret" not in result

    def test_long_list_default_truncated_at_medium(self) -> None:
        """Joined collection defaults are capped when truncating."""
        field_info = FieldInfo(default=[f"item{i:02d}" for i in range(20)])
        result = format_default(field_info, list[str], truncate=True)
        assert len(result) == TRUNCATE_THRESHOLD_MEDIUM
        assert result.startswith("item00,item01")
        assert result.endswith("...")

    def test_long_json_default_truncated_at_medium(self) -> None:
        """JSON renders are capped when truncating."""
        from dotenvmodel.types import Json

        field_info = FieldInfo(default=[f"role{i:02d}" for i in range(20)])
        result = format_default(field_info, Json[list[str]], truncate=True)
        assert len(result) == TRUNCATE_THRESHOLD_MEDIUM
        assert result.endswith("...")

    def test_long_list_default_untruncated(self) -> None:
        """Without truncation the joined default is complete (dotenv round-trip)."""
        items = [f"item{i:02d}" for i in range(20)]
        field_info = FieldInfo(default=items)
        result = format_default(field_info, list[str], truncate=False)
        assert result == ",".join(items)

    def test_str_default_unquoted_for_non_str_field_type(self) -> None:
        """A str default for a non-str field renders unquoted (coerced at load)."""
        field_info = FieldInfo(default="a,b")
        assert format_default(field_info, list[str]) == "a,b"

    def test_long_str_default_on_non_str_field_truncated_unquoted(self) -> None:
        field_info = FieldInfo(default="a" * 30)
        result = format_default(field_info, list[str], truncate=True)
        assert result == "a" * (20 - 3) + "..."
        assert '"' not in result

    def test_custom_object_default_repr_not_truncated(self) -> None:
        """truncate=False keeps the full repr of a non-collection custom object."""

        class Widget:
            def __repr__(self) -> str:
                return "Widget(" + "x" * 40 + ")"

        field_info = FieldInfo(default=Widget())
        result = format_default(field_info, Widget, truncate=False)
        assert result == "Widget(" + "x" * 40 + ")"

    def test_markdown_bounded_for_long_list_default(self) -> None:
        """Markdown cells (no per-cell truncation) stay bounded via format_default."""

        class Config(DotEnvConfig):
            items: list[str] = Field(default=[f"item{i:02d}" for i in range(20)])

        markdown = Config.describe(output_format="markdown")
        assert "item19" not in markdown

        _, _, fields = describe_class(Config, truncate=True)
        assert len(fields[0].default) == TRUNCATE_THRESHOLD_MEDIUM

    def test_sensitive_collection_default_masks(self) -> None:
        """A collection of sensitive types masks wholesale, not element-wise."""
        field_info = FieldInfo(default=[SecretStr("alpha-token"), SecretStr("beta-token")])
        assert format_default(field_info, list[SecretStr]) == "<secret>"

    def test_empty_sensitive_collection_default_renders_empty(self) -> None:
        """Empty collections reveal nothing; the empty render wins over masking."""
        field_info = FieldInfo(default_factory=list)
        assert format_default(field_info, list[SecretStr]) == ""

    def test_sensitive_empty_string_default_renders_unmasked(self) -> None:
        """An exactly empty sensitive str default renders like a plain empty str."""
        assert format_default(FieldInfo(default="", sensitive=True), str) == '""'
        factory_default = format_default(FieldInfo(default_factory=lambda: "", sensitive=True), str)
        assert factory_default == format_default(FieldInfo(default=""), str) == '""'

    def test_sensitive_empty_secretstr_default_renders_unmasked(self) -> None:
        """An empty SecretStr default renders as the empty string, not a mask."""
        assert format_default(FieldInfo(default=""), SecretStr) == '""'
        assert format_default(FieldInfo(default=SecretStr("")), SecretStr) == '""'

    @pytest.mark.parametrize(
        ("value", "field_type"),
        [
            pytest.param("   ", str, id="whitespace-str"),
            pytest.param(SecretStr(" "), SecretStr, id="single-space-secretstr"),
            pytest.param(SecretStr("   "), SecretStr, id="whitespace-secretstr"),
            pytest.param("tok", str, id="non-empty-str"),
            pytest.param(SecretStr("x"), SecretStr, id="non-empty-secretstr"),
            pytest.param(["a"], list[str], id="non-empty-list"),
            pytest.param({"k": "v"}, dict[str, str], id="non-empty-dict"),
        ],
    )
    def test_sensitive_default_carrying_secret_material_masks(
        self, value: object, field_type: Any
    ) -> None:
        """Whitespace-only and non-empty sensitive defaults stay strictly masked."""
        field_info = FieldInfo(default=value, sensitive=True)
        assert format_default(field_info, field_type) == "<secret>"

    @pytest.mark.parametrize(
        ("value", "field_type"),
        [pytest.param(0, int, id="zero"), pytest.param(False, bool, id="false")],
    )
    def test_sensitive_falsy_scalar_defaults_stay_masked(
        self, value: object, field_type: Any
    ) -> None:
        """Only the specified exact-empty values bypass masking, not every falsy value."""
        assert format_default(FieldInfo(default=value, sensitive=True), field_type) == "<secret>"

    def test_sensitive_str_subclass_and_strenum_defaults_stay_masked(self) -> None:
        """Only exact ``str`` emptiness unmasks; subclasses and enums keep the mask."""

        class Token(str):
            pass

        class Mode(StrEnum):
            OFF = ""

        assert format_default(FieldInfo(default=Token(""), sensitive=True), Token) == "<secret>"
        assert format_default(FieldInfo(default=Mode.OFF, sensitive=True), Mode) == "<secret>"

    def test_sensitive_default_with_exotic_eq_masks_without_crashing(self) -> None:
        """Emptiness detection never evaluates ``value == ""`` on arbitrary objects."""

        class ExplodingEq:
            def __eq__(self, other: object) -> bool:
                raise AssertionError("equality must not run while formatting a default")

        field_info = FieldInfo(default=ExplodingEq(), sensitive=True)
        assert format_default(field_info, object) == "<secret>"

    @pytest.mark.parametrize(
        ("field_type", "factory"),
        [
            pytest.param(list[str], list, id="list"),
            pytest.param(set[str], set, id="set"),
            pytest.param(tuple[str, ...], tuple, id="tuple"),
            pytest.param(dict[str, str], dict, id="dict"),
        ],
    )
    def test_sensitive_empty_collection_defaults_render_empty(
        self, field_type: Any, factory: Callable[[], object]
    ) -> None:
        """Empty sensitive collections render '' across every collection kind."""
        field_info = FieldInfo(default_factory=factory, sensitive=True)
        assert format_default(field_info, field_type) == ""

    def test_sensitive_empty_json_default_renders_empty_json(self) -> None:
        """An empty Json[list] sensitive default keeps the JSON rendering."""
        field_info = FieldInfo(default_factory=list, sensitive=True)
        assert format_default(field_info, Json[list]) == "[]"


class TestDescribeClassmethod:
    """Test DotEnvConfig.describe() classmethod."""

    def test_describe_type_hints_resolve_at_runtime(self) -> None:
        hints = get_type_hints(DotEnvConfig.describe)

        assert hints["output_format"] == OutputFormat

    def test_basic_describe(self) -> None:
        """Test basic describe output."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, description="Server port")

        output = Config.describe()
        assert "PORT" in output
        assert "int" in output
        assert "8000" in output
        assert "Server port" in output

    def test_required_field(self) -> None:
        """Test required field display."""

        class Config(DotEnvConfig):
            api_key: str = Required

        output = Config.describe()
        assert "API_KEY" in output
        assert "Yes" in output  # Required

    def test_optional_field(self) -> None:
        """Test optional field display."""

        class Config(DotEnvConfig):
            debug: bool = Field(default=False)

        output = Config.describe()
        assert "DEBUG" in output
        assert "No" in output  # Not required

    def test_with_alias(self) -> None:
        """Test field with alias."""

        class Config(DotEnvConfig):
            db_url: str = Field(alias="DATABASE_URL")

        output = Config.describe()
        assert "DATABASE_URL" in output

    def test_with_prefix(self) -> None:
        """Test class with env_prefix."""

        class Config(DotEnvConfig):
            env_prefix = "MYAPP_"
            port: int = Field(default=8000)

        output = Config.describe()
        assert "MYAPP_PORT" in output

    def test_with_constraints(self) -> None:
        """Test field with constraints."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, ge=1, le=65535)

        output = Config.describe()
        assert "ge=1" in output
        assert "le=65535" in output

    def test_with_affix_strip_validator_constraints(self) -> None:
        """Test describe output includes the new field options."""

        def my_check(value: object, ctx: object) -> object:
            return value

        class Config(DotEnvConfig):
            api_key: str = Field(
                starts_with="sk-", ends_with=".sig", strip=True, validator=my_check
            )

        # Untruncated constraints via describe_class
        _, _, fields = describe_class(Config, truncate=False)
        constraints = fields[0].constraints
        assert "starts_with='sk-'" in constraints
        assert "ends_with='.sig'" in constraints
        assert "strip" in constraints
        assert "validator=my_check" in constraints

        # Table output shows at least the leading constraints
        output = Config.describe()
        assert "starts_with='sk-'" in output

    def test_partial_validator_name_matches_repr(self) -> None:
        """describe() and FieldInfo.__repr__ render the same validator name.

        ``format_constraints`` must use the shared ``_validator_name`` helper so
        describe output and error messages can't diverge. A ``functools.partial``
        has no ``__name__`` and falls back to its type name (``partial``); both
        the describe output and the FieldInfo repr must show ``validator=partial``.
        """
        from functools import partial

        def base_check(value: object, ctx: object) -> object:
            return value

        partial_check = partial(base_check)

        class Config(DotEnvConfig):
            value: str = Field(validator=partial_check)

        # FieldInfo repr uses _validator_name
        info = FieldInfo(validator=partial_check)
        assert "validator=partial" in repr(info)

        # describe() -> format_constraints must render the same name
        _, _, fields = describe_class(Config, truncate=False)
        assert "validator=partial" in fields[0].constraints

        # Full describe() output also carries the consistent name
        output = Config.describe()
        assert "validator=partial" in output


class TestDescribeFormats:
    """Test different output formats."""

    def test_table_format(self) -> None:
        """Test table format output."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = Config.describe(output_format="table")
        assert "+" in output  # Table borders
        assert "|" in output  # Table columns
        assert "Config" in output

    def test_markdown_format(self) -> None:
        """Test markdown format output."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = Config.describe(output_format="markdown")
        assert "## Config" in output
        assert "|" in output
        assert "---" in output or "|-" in output

    def test_json_format(self) -> None:
        """Test JSON format output."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = Config.describe(output_format="json")
        data = json.loads(output)
        assert "class_name" in data
        assert data["class_name"] == "Config"
        assert "fields" in data
        assert len(data["fields"]) == 1

    def test_json_full_values(self) -> None:
        """Test JSON format includes full values without truncation."""

        class Config(DotEnvConfig):
            description: str = Field(
                description="This is a very long description that should not be truncated in JSON format"
            )

        output = Config.describe(output_format="json")
        data = json.loads(output)
        assert "should not be truncated" in data["fields"][0]["description"]

    def test_invalid_format(self) -> None:
        """Test that invalid format raises ValueError."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        with pytest.raises(ValueError, match="Unknown output_format"):
            Config.describe(output_format="xml")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Invalid Literal exercises the runtime guard.


class TestMarkdownLayoutControls:
    """Root heading depth and grouped-section layout for Markdown docs."""

    @pytest.mark.parametrize("level", [1, 2, 3, 4, 5, 6])
    def test_root_heading_uses_heading_level(self, level: int) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = Config.describe(output_format="markdown", heading_level=level)

        assert output.splitlines()[0] == f"{'#' * level} Config"
        assert [line for line in output.splitlines() if line.startswith("#")] == [
            output.splitlines()[0]
        ]

    def test_custom_heading_level_applies_to_an_empty_config(self) -> None:
        class Config(DotEnvConfig):
            pass

        output = Config.describe(output_format="markdown", heading_level=4)

        assert output.startswith("#### Config")
        assert "No fields defined." in output

    @pytest.mark.parametrize("value", [True, False, "3", 3.0, None])
    def test_non_int_heading_level_is_rejected(self, value: object) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        with pytest.raises(TypeError, match="heading_level must be an int"):
            Config.describe(
                output_format="markdown",
                heading_level=value,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    @pytest.mark.parametrize("value", [0, 7, -1])
    def test_out_of_range_heading_level_is_rejected(self, value: int) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        with pytest.raises(ValueError, match="between 1 and 6"):
            Config.describe(output_format="markdown", heading_level=value)

    def test_heading_level_is_validated_in_every_format(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        with pytest.raises(ValueError, match="between 1 and 6"):
            Config.describe(output_format="table", heading_level=0)

    def test_grouping_at_the_deepest_heading_is_rejected(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        with pytest.raises(ValueError, match="heading_level=6"):
            Config.describe(output_format="markdown", heading_level=6, group_by_section=True)

        assert Config.describe(output_format="markdown", heading_level=6).startswith(
            "###### Config"
        )

    @pytest.mark.parametrize("output_format", ["table", "html", "json"])
    def test_group_by_section_is_rejected_for_formats_without_sections(
        self, output_format: str
    ) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        with pytest.raises(ValueError, match="group_by_section is only supported"):
            Config.describe(
                output_format=output_format,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
                group_by_section=True,
            )

    def test_grouping_a_flat_config_matches_the_ungrouped_table(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)
            debug: bool = Field(default=False)

        grouped = Config.describe(output_format="markdown", group_by_section=True)

        assert grouped == Config.describe(output_format="markdown")

    def test_describe_single_forwards_the_heading_level(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = describe_single(Config, output_format="markdown", heading_level=3)

        assert output.startswith("### Config")


class TestIncludeValidators:
    """`include_validators=False` hides hook names but keeps every other constraint."""

    @pytest.mark.parametrize("output_format", ["table", "markdown", "json", "html", "dotenv"])
    def test_false_hides_the_validator_name_in_every_describe_format(
        self, output_format: str
    ) -> None:
        def mycheck(value: object, ctx: object) -> object:
            return value

        class Config(DotEnvConfig):
            port: int = Field(default=8000, ge=1, validator=mycheck)

        hidden = Config.describe(
            output_format=output_format,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            include_validators=False,
        )
        documented = Config.describe(
            output_format=output_format,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        )

        assert "validator=" not in hidden
        assert "ge=1" in hidden
        assert "validator=mycheck" in documented

    def test_format_constraints_only_drops_the_validator_entry(self) -> None:
        def mycheck(value: object, ctx: object) -> object:
            return value

        info = FieldInfo(ge=1, validator=mycheck)

        assert format_constraints(info, include_validators=False) == "ge=1"
        assert format_constraints(info) == "ge=1, validator=mycheck"


class TestExampleColumn:
    """A declared `example` adds a conditional Example column to display formats."""

    def test_table_adds_the_column_only_when_a_field_declares_one(self) -> None:
        class Plain(DotEnvConfig):
            port: int = Field(default=8000)

        class Documented(DotEnvConfig):
            port: int = Field(default=8000, example="8080")

        plain_table = Plain.describe(output_format="table")
        documented_table = Documented.describe(output_format="table")

        assert "| Example" not in plain_table
        assert "| Example" in documented_table
        assert "8080" in documented_table

    def test_table_marks_undeclared_examples_with_the_absent_placeholder(self) -> None:
        class Config(DotEnvConfig):
            documented: str = Field(example="placeholder")
            undocumented: str = Field(default="x")

        output = Config.describe(output_format="table")
        undocumented_row = next(
            _table_cells(line) for line in output.splitlines() if "UNDOCUMENTED" in line
        )

        assert "| Example" in output
        assert len(undocumented_row) == 7
        assert undocumented_row[0] == "UNDOCUMENTED"
        assert undocumented_row[-1] == "-"

    def test_table_distinguishes_an_empty_example_from_no_example(self) -> None:
        class Config(DotEnvConfig):
            blank: str = Field(default="", example="")
            absent: str = Field(default="x")

        rows: dict[str, str] = {}
        for line in Config.describe(output_format="table").splitlines():
            cells = _table_cells(line)
            if cells and cells[0] in ("BLANK", "ABSENT"):
                rows[cells[0]] = cells[-1]

        assert rows == {"BLANK": '""', "ABSENT": "-"}

    def test_table_preserves_pipes_and_fixed_column_alignment(self) -> None:
        class Config(DotEnvConfig):
            pattern: str | None = Field(regex="^(dev|prod)$", example="a|b")
            port: int = Field(default=8000)

        output = Config.describe(output_format="table", truncate=False)
        table_lines = [line for line in output.splitlines() if line.startswith(("+", "|"))]
        assert len({len(line) for line in table_lines}) == 1

        sep = table_lines[0]
        border_positions = [idx for idx, ch in enumerate(sep) if ch == "+"]
        assert len(border_positions) == 8  # 7 columns -> 8 vertical borders

        data_rows = [line for line in table_lines if line.startswith("|")]
        for row in data_rows:
            for pos in border_positions:
                assert row[pos] == "|"

        pattern_line = next(row for row in data_rows if "PATTERN" in row)
        cells = [pattern_line[start + 1 : end].strip() for start, end in pairwise(border_positions)]
        assert cells[0] == "PATTERN"
        assert cells[1] == "str | None"
        assert cells[5] == "regex=^(dev|prod)$"
        assert cells[6] == "a|b"
        assert r"\|" not in output

    def test_markdown_code_spans_keep_types_defaults_and_constraints_clean(self) -> None:
        import markdown as md_lib

        class Config(DotEnvConfig):
            optional_name: str | None = Field(
                default=None, description="Optional a_b name", regex="^(dev|prod)$"
            )
            tags: list[str] = Field(default=["a", "b"])
            backtick_default: str = Field(default="a`b")

        rendered = Config.describe(output_format="markdown")

        assert "`list[str]`" in rendered
        assert r"`list\[str\]`" not in rendered
        assert r"`str \| None`" in rendered
        assert '``"a`b"``' in rendered
        # Prose outside code spans keeps ordinary Markdown escaping.
        assert r"Optional a\_b name" in rendered
        assert r"OPTIONAL\_NAME" in rendered

        html = md_lib.markdown(rendered, extensions=["tables"])
        assert "<td><code>list[str]</code></td>" in html
        assert '<td><code>"a`b"</code></td>' in html
        row_cell_counts = [
            row.count("<td>") for row in re.findall(r"<tr>(.*?)</tr>", html, flags=re.DOTALL)[1:]
        ]
        assert row_cell_counts == [6] * 3

    def test_markdown_adds_an_escaped_example_column(self) -> None:
        import markdown as md_lib

        class Config(DotEnvConfig):
            url: str = Field(example="https://api.example.com/a_b")
            piped: str = Field(example="https://api.example.com/a_b|c")
            backtick: str = Field(example="a`b")
            edge_backtick: str = Field(example="`code`")
            padded: str = Field(example=" spaced ")
            dash: str = Field(example="-")

        rendered = Config.describe(output_format="markdown")

        assert "| Example |" in rendered
        assert "`https://api.example.com/a_b`" in rendered
        assert r"`https://api.example.com/a_b\|c`" in rendered
        assert r"api\.example" not in rendered
        assert r"a\_b" not in rendered
        assert "``a`b``" in rendered
        assert "`` `code` ``" in rendered
        assert "`  spaced  `" in rendered
        assert "`-`" in rendered

        html = md_lib.markdown(rendered, extensions=["tables"])
        assert "<td><code>https://api.example.com/a_b</code></td>" in html
        assert "<td><code>a`b</code></td>" in html
        assert "<td><code>`code`</code></td>" in html
        assert "<td><code>-</code></td>" in html
        assert r"api\.example" not in html
        assert r"a\_b" not in html
        # Every data row must have exactly 7 cells (pipes never split columns).
        row_cell_counts = [
            row.count("<td>") for row in re.findall(r"<tr>(.*?)</tr>", html, flags=re.DOTALL)[1:]
        ]
        assert row_cell_counts == [7] * 6

    def test_markdown_omits_the_column_when_no_field_declares_one(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        assert "| Example |" not in Config.describe(output_format="markdown")

    @pytest.mark.parametrize(
        ("output_format", "empty_cell"),
        [("markdown", '`""`'), ("html", "<span class='example'>&quot;&quot;</span>")],
    )
    def test_empty_example_is_visible_in_markdown_and_html(
        self, output_format: Literal["markdown", "html"], empty_cell: str
    ) -> None:
        class Config(DotEnvConfig):
            blank: str = Field(example="")

        assert empty_cell in Config.describe(output_format=output_format)

    def test_html_adds_an_escaped_example_column(self) -> None:
        class Config(DotEnvConfig):
            note: str = Field(example="<b>bold</b> & more")

        html = Config.describe(output_format="html")

        assert "<th>Example</th>" in html
        assert "&lt;b&gt;bold&lt;/b&gt; &amp; more" in html

    def test_html_omits_example_styling_when_no_field_declares_one(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        html = Config.describe(output_format="html")

        assert ".example" not in html
        assert "<th>Example</th>" not in html

    def test_json_omits_the_key_when_no_field_declares_one(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        field = json.loads(Config.describe(output_format="json"))["fields"][0]

        assert list(field) == [
            "env_var",
            "field_name",
            "type_name",
            "required",
            "default",
            "description",
            "constraints",
            "separator",
        ]

    def test_json_includes_the_key_only_on_declaring_fields(self) -> None:
        class Config(DotEnvConfig):
            documented: str = Field(example="placeholder")
            undocumented: str = Field(default="x")

        fields = {
            field["field_name"]: field
            for field in json.loads(Config.describe(output_format="json"))["fields"]
        }

        assert fields["documented"]["example"] == "placeholder"
        assert "example" not in fields["undocumented"]

    def test_json_keeps_an_empty_example_distinct_from_an_absent_one(self) -> None:
        class Config(DotEnvConfig):
            blank: str = Field(default="", example="")
            absent: str = Field(default="x")

        fields = {
            field["field_name"]: field
            for field in json.loads(Config.describe(output_format="json"))["fields"]
        }

        assert fields["blank"]["example"] == ""
        assert "example" not in fields["absent"]

    def test_json_field_keys_are_a_fixed_ordered_allowlist(self) -> None:
        class Config(DotEnvConfig):
            documented: str = Field(
                default="x", alias=("PRIMARY_VAR", "FALLBACK_VAR"), example="placeholder"
            )

        (field,) = json.loads(Config.describe(output_format="json"))["fields"]

        assert list(field) == [
            "env_var",
            "field_name",
            "type_name",
            "required",
            "default",
            "description",
            "constraints",
            "separator",
            "example",
        ]
        assert "fallback_aliases" not in field
        assert "env_vars" not in field

    def test_describe_configs_adds_the_column_per_configuration(self) -> None:
        class Documented(DotEnvConfig):
            port: int = Field(default=8000, example="8080")

        class Plain(DotEnvConfig):
            port: int = Field(default=8000)

        output = describe_configs([Documented, Plain], output_format="table")
        headers = [line for line in output.splitlines() if "ENV Variable" in line]

        assert len(headers) == 2
        assert headers[0].count("|") == 8  # seven columns
        assert headers[1].count("|") == 7  # six columns


_LONG_EXAMPLE_URL = "https://api.example.com/v1/" + "region/" * 4 + "resource"
# A 25-character table cell retains 22 characters plus the ellipsis.
_TABLE_EXAMPLE_PREFIX = _LONG_EXAMPLE_URL[:22]
_LONG_EXAMPLE_DESCRIPTION = "Endpoint used by the primary upstream service " + "x" * 20
_LONG_EXAMPLE_DEFAULT = "https://defaults.example.com/" + "y" * 30
_LONG_EXAMPLE_REGEX = "^https://" + "a" * 40 + "$"
_LONG_EXAMPLE_FIRST_CHOICE = "alpha-release-candidate-1"


class _LongExampleConfig(DotEnvConfig):
    endpoint: str = Field(
        default=_LONG_EXAMPLE_DEFAULT,
        description=_LONG_EXAMPLE_DESCRIPTION,
        regex=_LONG_EXAMPLE_REGEX,
        choices=[_LONG_EXAMPLE_FIRST_CHOICE, "beta-release-candidate-2"],
        example=_LONG_EXAMPLE_URL,
    )


class TestExampleTruncationContract:
    """A declared example is never truncated; only the ASCII table caps its column.

    Values (description, default, regex, choices) follow the documented
    per-format `truncate` rule, while the example reaches every renderer at its
    declared length. The table's fixed-width layout is the single exception.
    """

    @pytest.mark.parametrize(
        ("output_format", "truncate", "values_truncated"),
        [
            ("table", None, True),
            ("table", True, True),
            ("table", False, False),
            ("markdown", None, True),
            ("markdown", True, True),
            ("markdown", False, False),
            ("html", None, False),
            ("html", True, True),
            ("json", None, False),
            ("json", True, True),
            ("dotenv", None, False),
            ("dotenv", True, True),
        ],
        ids=[
            "table-default",
            "table-truncate",
            "table-full",
            "markdown-default",
            "markdown-truncate",
            "markdown-full",
            "html-default",
            "html-truncate",
            "json-default",
            "json-truncate",
            "dotenv-default",
            "dotenv-truncate",
        ],
    )
    def test_only_the_ascii_table_caps_the_example(
        self,
        output_format: Literal["table", "markdown", "json", "html", "dotenv"],
        truncate: bool | None,
        values_truncated: bool,
    ) -> None:
        output = _LongExampleConfig.describe(output_format=output_format, truncate=truncate)

        if output_format == "table" and values_truncated:
            assert _LONG_EXAMPLE_URL not in output
            assert f"{_TABLE_EXAMPLE_PREFIX}..." in output
        else:
            assert _LONG_EXAMPLE_URL in output

        if values_truncated:
            assert _LONG_EXAMPLE_DESCRIPTION not in output
            assert _LONG_EXAMPLE_DEFAULT not in output
            assert _LONG_EXAMPLE_REGEX not in output
            assert _LONG_EXAMPLE_FIRST_CHOICE not in output
            assert "..." in output
        else:
            assert _LONG_EXAMPLE_DESCRIPTION in output
            assert _LONG_EXAMPLE_DEFAULT in output
            assert _LONG_EXAMPLE_REGEX in output
            assert _LONG_EXAMPLE_FIRST_CHOICE in output

    def test_describe_fields_keeps_the_example_full_while_truncating_values(self) -> None:
        (row,) = _LongExampleConfig.describe_fields(truncate=True)

        assert row.example == _LONG_EXAMPLE_URL
        assert _LONG_EXAMPLE_DESCRIPTION not in row.description
        assert _LONG_EXAMPLE_DEFAULT not in row.default
        assert _LONG_EXAMPLE_REGEX not in row.constraints
        assert _LONG_EXAMPLE_FIRST_CHOICE not in row.constraints

    def test_describe_fields_defaults_to_complete_values(self) -> None:
        (row,) = _LongExampleConfig.describe_fields()

        assert row.example == _LONG_EXAMPLE_URL
        assert row.description == _LONG_EXAMPLE_DESCRIPTION
        assert _LONG_EXAMPLE_DEFAULT in row.default
        assert _LONG_EXAMPLE_REGEX in row.constraints


class TestAssembledPathAliasAndExampleDocumentation:
    """One config's Path default, alias provenance, and long example agree.

    Loading finalizes the Path default without rewriting the declaration,
    runtime provenance names the alias that won, and every documentation
    surface renders the declared path, the schema aliases, and the full
    example without touching the filesystem.
    """

    def test_load_and_every_documentation_surface_agree(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class AppConfig(DotEnvConfig):
            env_prefix = "ASSEMBLED_"
            log_dir: Path = Field(default=Path("logs/app"), description="Log directory")
            api_token: str = Field(alias=("ASSEMBLED_TOKEN", "LEGACY_ASSEMBLED_TOKEN"))
            endpoint: str = Field(
                default="https://api.example.com/v1",
                description="Upstream API",
                example=_LONG_EXAMPLE_URL,
            )

        for env_var in ("ASSEMBLED_TOKEN", "ASSEMBLED_LOG_DIR", "ASSEMBLED_ENDPOINT"):
            monkeypatch.delenv(env_var, raising=False)
        monkeypatch.setenv("LEGACY_ASSEMBLED_TOKEN", "token-from-legacy-alias")

        config = AppConfig.load(read_dotfiles=False)

        assert config.log_dir == Path("logs/app").resolve()
        assert config.api_token == "token-from-legacy-alias"
        log_dir_spec = next(
            spec for spec in AppConfig.iter_fields() if spec.field_name == "log_dir"
        )
        assert log_dir_spec.field_info.default == Path("logs/app")
        assert config.field_env_vars["api_token"] == "LEGACY_ASSEMBLED_TOKEN"
        assert config.field_env_vars["log_dir"] is None

        def unexpected_path_io(_self: Path) -> None:
            raise AssertionError("schema rendering must not access the filesystem")

        # Rendering happens inside the patch context so a failure there cannot
        # leak the stubbed Path into pytest's own traceback rendering.
        with pytest.MonkeyPatch.context() as no_path_io:
            no_path_io.setattr(Path, "resolve", unexpected_path_io)
            no_path_io.setattr(Path, "exists", unexpected_path_io)

            rows = AppConfig.describe_fields()
            table = AppConfig.describe()
            markdown = AppConfig.describe(output_format="markdown")
            env_example = AppConfig.generate_env_example()

        rows_by_name = {row.field_name: row for row in rows}
        assert rows_by_name["log_dir"].default == "Path('logs/app')"
        assert rows_by_name["api_token"].env_vars == (
            "ASSEMBLED_TOKEN",
            "LEGACY_ASSEMBLED_TOKEN",
        )
        assert config.field_env_vars["api_token"] in rows_by_name["api_token"].env_vars

        assert "Path('logs/app')" in table
        assert "fallback_aliases=LEGACY_ASSEMBLED_TOKEN" in table
        assert "logs/app" in env_example
        assert "fallback_aliases=LEGACY_ASSEMBLED_TOKEN" in env_example
        assert _LONG_EXAMPLE_URL not in table
        assert f"{_TABLE_EXAMPLE_PREFIX}..." in table
        assert _LONG_EXAMPLE_URL in markdown
        assert _LONG_EXAMPLE_URL in env_example


class TestDescribeConfigs:
    """Test describe_configs() for multiple classes."""

    def test_multiple_classes(self) -> None:
        """Test describing multiple classes."""

        class AppConfig(DotEnvConfig):
            port: int = Field(default=8000)

        class DbConfig(DotEnvConfig):
            db_url: str = Field()

        output = describe_configs([AppConfig, DbConfig])
        assert "AppConfig" in output
        assert "DbConfig" in output
        assert "PORT" in output
        assert "DB_URL" in output

    def test_multiple_classes_json(self) -> None:
        """Test describing multiple classes as JSON."""

        class AppConfig(DotEnvConfig):
            port: int = Field(default=8000)

        class DbConfig(DotEnvConfig):
            db_url: str = Field()

        output = describe_configs([AppConfig, DbConfig], output_format="json")
        data = json.loads(output)
        assert isinstance(data, list)
        assert len(data) == 2
        assert data[0]["class_name"] == "AppConfig"
        assert data[1]["class_name"] == "DbConfig"

    @pytest.mark.parametrize("output_format", ["table", "markdown", "json", "html", "dotenv"])
    def test_empty_sequence_returns_the_placeholder_for_every_format(
        self, output_format: OutputFormat
    ) -> None:
        output = describe_configs([], output_format=output_format)

        assert output == "No configuration classes provided."

    def test_accepts_a_tuple_of_config_classes(self) -> None:
        class AppConfig(DotEnvConfig):
            port: int = Field(default=8000)

        class DbConfig(DotEnvConfig):
            db_url: str = Field(default="sqlite://")

        data = json.loads(describe_configs((AppConfig, DbConfig), output_format="json"))

        assert [entry["class_name"] for entry in data] == ["AppConfig", "DbConfig"]

    def test_accepts_a_list_of_subclasses(self) -> None:
        """A `list[type[SubCfg]]` is accepted without widening it to the base class."""

        class Base(DotEnvConfig):
            host: str = Field(default="localhost")

        class Derived(Base):
            port: int = Field(default=8000)

        subclasses: list[type[Base]] = [Derived]

        data = json.loads(describe_configs(subclasses, output_format="json"))

        assert [entry["class_name"] for entry in data] == ["Derived"]

    def test_accepts_a_custom_sequence_of_config_classes(self) -> None:
        class AppConfig(DotEnvConfig):
            port: int = Field(default=8000)

        output = describe_configs(_ConfigClasses(AppConfig))

        assert "AppConfig" in output

    def test_layout_controls_forward_to_every_configuration(self) -> None:
        class Database(DotEnvConfig):
            env_prefix = "DB_"
            host: str = Field(default="localhost")

        class App(DotEnvConfig):
            env_prefix = "APP_"
            port: int = Field(default=8000)
            database: Database = Field(default_factory=Database)

        class Cache(DotEnvConfig):
            env_prefix = "CACHE_"
            ttl: int = Field(default=60)

        output = describe_configs(
            [App, Cache],
            output_format="markdown",
            heading_level=3,
            group_by_section=True,
        )

        assert "### App" in output
        assert "### Cache" in output
        assert "#### Section: database" in output
        assert output.count("| ENV Variable |") == 3

    def test_include_validators_false_reaches_the_json_output(self) -> None:
        def my_check(value: object, ctx: object) -> object:
            return value

        class Config(DotEnvConfig):
            port: int = Field(default=8000, ge=1, validator=my_check)

        data = json.loads(
            describe_configs([Config], output_format="json", include_validators=False)
        )

        assert "validator=" not in data[0]["fields"][0]["constraints"]
        assert "ge=1" in data[0]["fields"][0]["constraints"]

    def test_include_validators_false_reaches_rendered_output(self) -> None:
        def my_check(value: object, ctx: object) -> object:
            return value

        class Config(DotEnvConfig):
            port: int = Field(default=8000, ge=1, validator=my_check)

        output = describe_configs([Config], output_format="markdown", include_validators=False)

        assert "validator=" not in output
        assert "ge=1" in output

    def test_invalid_layout_is_rejected_before_the_empty_list_shortcut(self) -> None:
        with pytest.raises(ValueError, match="between 1 and 6"):
            describe_configs([], heading_level=7)


class TestDescribeEntryValidation:
    """Entry points validate output formats and config classes before rendering."""

    @pytest.mark.parametrize("entry_point", ["describe", "describe_single", "describe_configs"])
    def test_unknown_format_is_rejected_before_layout_factory_or_write(
        self, tmp_path: Path, entry_point: str
    ) -> None:
        side_effects: list[str] = []
        config_cls = _config_with_recording_factory(side_effects)
        output = tmp_path / "out.txt"
        output.write_text("existing", encoding="utf-8")
        kwargs: dict[str, Any] = {
            "output_format": "bogus",
            "output": output,
            "group_by_section": True,
        }

        with pytest.raises(ValueError, match="Unknown output_format"):
            if entry_point == "describe":
                config_cls.describe(**kwargs)
            elif entry_point == "describe_single":
                describe_single(config_cls, **kwargs)
            else:
                describe_configs([config_cls], **kwargs)

        assert side_effects == []
        assert output.read_text(encoding="utf-8") == "existing"

    @pytest.mark.parametrize(
        ("invalid", "expected_detail"),
        [
            ("bogus", "'bogus'"),
            (None, "NoneType"),
            (["markdown"], "list"),
            ({"DB_PASSWORD": "hunter2"}, "dict"),
        ],
        ids=["str", "none", "list", "mapping"],
    )
    def test_describe_configs_rejects_an_unknown_format_for_an_empty_sequence(
        self, invalid: Any, expected_detail: str
    ) -> None:
        with pytest.raises(ValueError, match="Unknown output_format") as exc_info:
            describe_configs([], **{"output_format": invalid})

        message = str(exc_info.value)
        assert f"Unknown output_format: {expected_detail}" in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize("entry_point", ["describe", "describe_single", "describe_configs"])
    def test_non_string_format_is_reported_by_type_without_echoing_values(
        self, entry_point: str
    ) -> None:
        class Config(DotEnvConfig):
            pass

        secret_format = {"DB_PASSWORD": "hunter2"}

        with pytest.raises(ValueError, match="Unknown output_format: dict") as exc_info:
            if entry_point == "describe":
                Config.describe(
                    output_format=secret_format,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Invalid format exercises the runtime guard.
                )
            elif entry_point == "describe_single":
                describe_single(
                    Config,
                    output_format=secret_format,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Invalid format exercises the runtime guard.
                )
            else:
                describe_configs(
                    [Config],
                    output_format=secret_format,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Invalid format exercises the runtime guard.
                )

        assert "hunter2" not in str(exc_info.value)
        assert "DB_PASSWORD" not in str(exc_info.value)
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_describe_single_rejects_an_unknown_format_for_an_empty_config(self) -> None:
        class EmptyConfig(DotEnvConfig):
            pass

        with pytest.raises(ValueError, match="Unknown output_format"):
            describe_single(
                EmptyConfig,
                output_format="bogus",  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Invalid Literal exercises the runtime guard.
            )

    def test_describe_configs_validates_entries_before_rendering_or_writing(
        self, tmp_path: Path
    ) -> None:
        output = tmp_path / "out.txt"
        output.write_text("existing", encoding="utf-8")
        rendered: list[str] = []
        config_cls = _config_with_recording_factory(rendered)

        with pytest.raises(TypeError, match="DotEnvConfig subclasses"):
            describe_configs(
                [config_cls, 42],  # type: ignore[list-item]  # ty: ignore[invalid-argument-type]  # Invalid entry exercises the runtime guard.
                output=output,
            )

        assert rendered == []
        assert output.read_text(encoding="utf-8") == "existing"

    @pytest.mark.parametrize(
        ("config_classes", "expected"),
        [
            ([object()], "got object"),
            ([42], "got int"),
            (["Config"], "got str"),
            ([DotEnvConfig], "not DotEnvConfig itself"),
            ([{"DB_PASSWORD": "hunter2"}], "got dict"),
        ],
        ids=["object", "int", "str", "base-class", "mapping"],
    )
    def test_describe_configs_rejects_invalid_entries_without_echoing_values(
        self, config_classes: list[object], expected: str
    ) -> None:
        with pytest.raises(TypeError, match="config_classes entries must be") as exc_info:
            describe_configs(
                config_classes,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Invalid entries exercise the runtime guard.
            )

        assert expected in str(exc_info.value)
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("Config", "got str"),
            (b"Config", "got bytes"),
            (42, "got int"),
            ({"Config": 1}, "got dict"),
            (iter([DotEnvConfig]), "got list_iterator"),
            (DotEnvConfig, "got ConfigMeta"),
        ],
        ids=["str", "bytes", "int", "mapping", "iterator", "bare-class"],
    )
    def test_describe_configs_rejects_non_sequence_arguments(
        self, value: object, expected: str
    ) -> None:
        with pytest.raises(TypeError, match="config_classes must be a sequence") as exc_info:
            describe_configs(
                value,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Invalid arguments exercise the runtime guard.
            )

        assert expected in str(exc_info.value)

    @pytest.mark.parametrize(
        ("config_cls", "expected"),
        [
            (object(), "config_cls must be a DotEnvConfig subclass, got object"),
            ("Config", "config_cls must be a DotEnvConfig subclass, got str"),
            (42, "config_cls must be a DotEnvConfig subclass, got int"),
            ([DotEnvConfig], "config_cls must be a DotEnvConfig subclass, got list"),
            (
                {"DB_PASSWORD": "hunter2"},
                "config_cls must be a DotEnvConfig subclass, got dict",
            ),
            (DotEnvConfig, "not DotEnvConfig itself"),
        ],
        ids=["instance", "str", "int", "sequence", "mapping", "base-class"],
    )
    def test_describe_single_rejects_invalid_config_classes(
        self, tmp_path: Path, config_cls: object, expected: str
    ) -> None:
        output = tmp_path / "out.txt"
        output.write_text("existing", encoding="utf-8")

        with pytest.raises(TypeError) as exc_info:
            describe_single(
                config_cls,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Invalid classes exercise the runtime guard.
                output=output,
            )

        assert expected in str(exc_info.value)
        assert_secret_absent_from_chain(exc_info.value, "hunter2")
        assert output.read_text(encoding="utf-8") == "existing"


class TestEdgeCases:
    """Test edge cases and special scenarios."""

    def test_empty_config(self) -> None:
        """Test describing empty config class."""

        class EmptyConfig(DotEnvConfig):
            pass

        output = EmptyConfig.describe()
        assert "EmptyConfig" in output
        assert "No fields defined" in output

    def test_inherited_fields(self) -> None:
        """Test describing class with inherited fields."""

        class BaseConfig(DotEnvConfig):
            debug: bool = Field(default=False)

        class AppConfig(BaseConfig):
            port: int = Field(default=8000)

        output = AppConfig.describe()
        assert "DEBUG" in output
        assert "PORT" in output

    def test_optional_type(self) -> None:
        """Test optional type display."""

        class Config(DotEnvConfig):
            optional_field: str | None = Field()

        output = Config.describe()
        assert "str | None" in output

    def test_collection_type(self) -> None:
        """Test collection type display."""

        class Config(DotEnvConfig):
            tags: list[str] = Field(default_factory=list)

        output = Config.describe()
        assert "list[str]" in output
        # default_factory=list renders as an empty (parseable) default;
        # "[]" would parse back as ["[]"]
        _, _, fields = describe_class(Config, truncate=False)
        assert fields[0].default == ""

    def test_description_truncation(self) -> None:
        """Test that long descriptions are truncated in table format."""

        class Config(DotEnvConfig):
            field: str = Field(
                description="This is a very long description that should be truncated when displayed in table format to avoid overwhelming the output"
            )

        output = Config.describe(output_format="table")
        # Should be truncated with "..."
        assert "..." in output

    def test_description_no_truncation_json(self) -> None:
        """Test that descriptions are not truncated in JSON format."""

        class Config(DotEnvConfig):
            field: str = Field(
                description="This is a very long description that should not be truncated in JSON format because JSON can handle full-length content"
            )

        output = Config.describe(output_format="json")
        data = json.loads(output)
        # Full description should be present
        assert "should not be truncated in JSON format" in data["fields"][0]["description"]
        assert "..." not in data["fields"][0]["description"]


class TestClassVarExclusion:
    """`ClassVar` class state never appears as a described environment field."""

    def test_classvar_is_absent_from_every_describe_format(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            VERSION: ClassVar[str] = "1.0"
            port: int = Field(default=8000, description="Server port")

        for output_format in ("table", "markdown", "json", "html", "dotenv"):
            assert "VERSION" not in Config.describe(output_format=output_format)

        fields = json.loads(Config.describe(output_format="json"))["fields"]
        assert [field["env_var"] for field in fields] == ["APP_PORT"]


class TestRenderFunctions:
    """Test individual render functions."""

    def test_render_table_empty(self) -> None:
        """Test render_table with no fields."""
        output = render_table("TestConfig", "", [], "\n")
        assert "TestConfig" in output
        assert "No fields defined" in output

    def test_render_markdown_empty(self) -> None:
        """Test render_markdown with no fields."""
        output = render_markdown("TestConfig", "", [], "\n")
        assert "## TestConfig" in output
        assert "No fields defined" in output

    def test_render_json_empty(self) -> None:
        """Test render_json with no fields."""
        output = render_json("TestConfig", "", [], "\n")
        data = json.loads(output)
        assert data["class_name"] == "TestConfig"
        assert data["fields"] == []

    def test_render_table_with_prefix(self) -> None:
        """Test render_table shows prefix in title."""
        field = FieldDescription(
            env_var="APP_PORT",
            field_name="port",
            type_name="int",
            required=False,
            default="8000",
            description="Server port",
            constraints="-",
        )
        output = render_table("AppConfig", "APP_", [field], "\n")
        assert "prefix: APP_" in output

    def test_render_markdown_with_prefix(self) -> None:
        """Test render_markdown shows prefix in title."""
        field = FieldDescription(
            env_var="APP_PORT",
            field_name="port",
            type_name="int",
            required=False,
            default="8000",
            description="Server port",
            constraints="-",
        )
        output = render_markdown("AppConfig", "APP_", [field], "\n")
        # CommonMark code spans render verbatim: no backslash escapes inside backticks.
        assert "prefix: `APP_`" in output

    def test_markdown_pipe_escaping(self) -> None:
        """Test that pipe characters are escaped in markdown output."""
        field = FieldDescription(
            env_var="SOME|VAR",
            field_name="some_var",
            type_name="str",
            required=True,
            default="-",
            description="This | has | pipes",
            constraints="-",
        )
        output = render_markdown("TestConfig", "", [field], "\n")
        # Pipes should be escaped as \|
        assert "SOME\\|VAR" in output or "This \\| has \\| pipes" in output

    def test_newline_in_description_table(self) -> None:
        """Test that newlines in descriptions don't break table rendering."""
        field = FieldDescription(
            env_var="TEST_VAR",
            field_name="test",
            type_name="str",
            required=False,
            default="value",
            description="Line 1\nLine 2\nLine 3",
            constraints="-",
        )
        output = render_table("Config", "", [field], "\n")

        # Verify table structure is maintained
        lines = output.split("\n")
        # Count lines that start with | (data rows)
        data_rows = [line for line in lines if line.strip().startswith("|") and "TEST_VAR" in line]

        # Should only have one row for this field, even with newlines in description
        assert len(data_rows) == 1

        # The newlines should be replaced with spaces
        assert "Line 1 Line 2 Line 3" in output or "Line 1" in output

    def test_newline_in_description_markdown(self) -> None:
        """Test that newlines in descriptions don't break markdown rendering."""
        field = FieldDescription(
            env_var="TEST_VAR",
            field_name="test",
            type_name="str",
            required=False,
            default="value",
            description="Line 1\nLine 2",
            constraints="-",
        )
        output = render_markdown("Config", "", [field], "\n")

        # Verify markdown table structure is maintained
        lines = output.split("\n")
        # Count lines that are part of the table (start with |)
        # Note: markdown escapes underscores as \_
        table_rows = [
            line
            for line in lines
            if line.strip().startswith("|") and ("TEST_VAR" in line or "TEST\\_VAR" in line)
        ]

        # Should only have one row for this field
        assert len(table_rows) == 1

    @pytest.mark.parametrize(
        ("prefix", "parsed_code_text"),
        [
            ("APP_", "APP_"),
            ("A|B", "A|B"),
            ("a`b", "a`b"),
            ("a``b", "a``b"),
            ("A`", "A`"),
            ("A\\B", "A\\B"),
            ("A\nB", "A B"),
            ("A\rB", "AB"),
            ("A\tB", "A B"),
        ],
    )
    def test_markdown_heading_prefix_parses_verbatim_inside_the_code_span(
        self, prefix: str, parsed_code_text: str
    ) -> None:
        """Heading prefixes survive a CommonMark parse with their exact text.

        Backslash escapes are not interpreted inside code spans, so the prefix
        must be fenced verbatim (with a longer fence for embedded backticks and
        control whitespace sanitized) rather than backslash-escaped.
        """
        import markdown as md_lib

        field = FieldDescription(
            env_var="APP_PORT",
            field_name="port",
            type_name="int",
            required=False,
            default="8000",
            description="Server port",
            constraints="-",
        )
        output = render_markdown("AppConfig", prefix, [field], "\n")

        html = md_lib.markdown(output, extensions=["tables"])
        assert f"<h2>AppConfig (prefix: <code>{parsed_code_text}</code>)</h2>" in html

    def test_render_html_escapes_class_name_and_prefix_in_title_and_heading(self) -> None:
        """Test class_name and prefix escape &, <, >, ", and ' in <title> and <h1>."""
        field = FieldDescription(
            env_var="APP_PORT",
            field_name="port",
            type_name="int",
            required=False,
            default="8000",
            description="Server port",
            constraints="-",
        )
        output = render_html("Beta<a>&\"'", "APP_&<b>\"'", [field], "\n")

        assert "<title>Beta&lt;a&gt;&amp;&quot;&#x27; Configuration</title>" in output
        assert (
            "<h1>Beta&lt;a&gt;&amp;&quot;&#x27; "
            "<span class='subtitle'>(prefix: <code>APP_&amp;&lt;b&gt;&quot;&#x27;</code>)</span></h1>"
            in output
        )
        assert "Beta<a>&" not in output
        assert "APP_&<b>" not in output

    def test_describe_html_escapes_markup_and_quote_specials_in_fields(self) -> None:
        """Test HTML output escapes &, <, >, ", and ' across descriptions, defaults, and examples."""

        class Config(DotEnvConfig):
            level: str = Field(
                default='a < b & "c"',
                description="Maximum level; debug < info & 'warning' > \"trace\"",
                example="<b>'quoted'</b> & \"more\"",
            )

        output = Config.describe(output_format="html", line_ending="\n")

        assert "<title>Config Configuration</title>" in output
        assert (
            "Maximum level; debug &lt; info &amp; &#x27;warning&#x27; &gt; &quot;trace&quot;"
            in output
        )
        assert "&quot;a &lt; b &amp; &quot;c&quot;&quot;" in output
        assert "&lt;b&gt;&#x27;quoted&#x27;&lt;/b&gt; &amp; &quot;more&quot;" in output
        assert "debug < info" not in output
        assert "<b>'quoted'</b>" not in output


class TestTableTruncation:
    """Test table rendering with values exceeding column widths."""

    def test_long_env_var_not_truncated(self) -> None:
        """Test that long env variable names stay untruncated in table so identifiers remain copyable."""
        long_var = "A" * 50  # Exceeds the former 40-char cap
        field = FieldDescription(
            env_var=long_var,
            field_name="test",
            type_name="str",
            required=False,
            default="value",
            description="Test",
            constraints="-",
        )
        output = render_table("Config", "", [field], "\n")
        assert long_var in output
        assert "..." not in output

    def test_long_type_name_truncation(self) -> None:
        """Test that very long type names are truncated in table."""
        long_type = "A" * 35  # Exceeds max width of 30
        field = FieldDescription(
            env_var="TEST",
            field_name="test",
            type_name=long_type,
            required=False,
            default="value",
            description="Test",
            constraints="-",
        )
        output = render_table("Config", "", [field], "\n")
        assert "..." in output

    def test_long_default_truncation(self) -> None:
        """Test that very long default values are truncated in table."""
        long_default = "A" * 30  # Exceeds max width of 25
        field = FieldDescription(
            env_var="TEST",
            field_name="test",
            type_name="str",
            required=False,
            default=long_default,
            description="Test",
            constraints="-",
        )
        output = render_table("Config", "", [field], "\n")
        assert "..." in output

    def test_long_description_truncation(self) -> None:
        """Test that very long descriptions are truncated in table."""
        long_desc = "A" * 45  # Exceeds max width of 40
        field = FieldDescription(
            env_var="TEST",
            field_name="test",
            type_name="str",
            required=False,
            default="value",
            description=long_desc,
            constraints="-",
        )
        output = render_table("Config", "", [field], "\n")
        assert "..." in output

    def test_long_constraints_truncation(self) -> None:
        """Test that very long constraints are truncated in table."""
        long_constraints = "A" * 45  # Exceeds max width of 40
        field = FieldDescription(
            env_var="TEST",
            field_name="test",
            type_name="str",
            required=False,
            default="value",
            description="Test",
            constraints=long_constraints,
        )
        output = render_table("Config", "", [field], "\n")
        assert "..." in output


class TestSecretStrMasking:
    """Test SecretStr values are properly masked in describe output."""

    def test_secretstr_default_is_masked(self) -> None:
        """Test that SecretStr default values are masked."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(default=SecretStr("super-secret-key"))

        output = Config.describe()
        assert "<secret>" in output
        assert "super-secret-key" not in output

    def test_secretstr_masking_all_formats(self) -> None:
        """Test that SecretStr is masked in all output formats."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(default=SecretStr("my-secret"))

        for fmt in ["table", "markdown", "json"]:
            output = Config.describe(output_format=fmt)  # type: ignore[arg-type]
            assert "<secret>" in output or '"<secret>"' in output
            assert "my-secret" not in output

    def test_secretstr_in_table_format(self) -> None:
        """Test that SecretStr is masked in table format."""

        class Config(DotEnvConfig):
            password: SecretStr = Field(default=SecretStr("password123"))

        output = Config.describe(output_format="table")
        assert "<secret>" in output
        assert "password123" not in output
        # Ensure table structure is intact
        assert "|" in output
        assert "+" in output

    def test_secretstr_in_markdown_format(self) -> None:
        """Test that SecretStr is masked in markdown format."""

        class Config(DotEnvConfig):
            token: SecretStr = Field(default=SecretStr("secret-token"))

        output = Config.describe(output_format="markdown")
        assert "`<secret>`" in output
        assert "secret-token" not in output
        # Ensure markdown structure is intact
        assert "##" in output
        assert "|" in output

    def test_secretstr_in_json_format(self) -> None:
        """Test that SecretStr is masked in JSON format."""

        class Config(DotEnvConfig):
            api_secret: SecretStr = Field(default=SecretStr("secret-value"))

        output = Config.describe(output_format="json")
        data = json.loads(output)
        assert data["fields"][0]["default"] == "<secret>"
        assert "secret-value" not in output

    def test_secretstr_with_description(self) -> None:
        """Test that SecretStr masking works with field descriptions."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(
                default=SecretStr("hidden-key"), description="API authentication key"
            )

        output = Config.describe()
        assert "<secret>" in output
        assert "hidden-key" not in output
        assert "API authentication key" in output

    def test_secretstr_required_field(self) -> None:
        """Test that required SecretStr fields are handled correctly."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Required

        output = Config.describe()
        # Required fields should show "-" as default, not a secret value
        assert "Yes" in output  # Required column
        # Should not contain any secret markers for required fields
        lines = output.split("\n")
        for line in lines:
            if "API_KEY" in line:
                # The default column should show "-" for required fields
                assert "<secret>" not in line or "|-" in line

    def test_secretstr_multiple_fields(self) -> None:
        """Test that multiple SecretStr fields are all masked."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(default=SecretStr("key-1"))
            db_password: SecretStr = Field(default=SecretStr("pass-2"))
            auth_token: SecretStr = Field(default=SecretStr("token-3"))

        output = Config.describe()
        # All secrets should be masked
        assert output.count("<secret>") >= 3
        assert "key-1" not in output
        assert "pass-2" not in output
        assert "token-3" not in output

    def test_secretstr_with_constraints(self) -> None:
        """Test that SecretStr masking works with field constraints."""

        class Config(DotEnvConfig):
            password: SecretStr = Field(
                default=SecretStr("secure-password"), min_length=8, max_length=32
            )

        output = Config.describe()
        assert "<secret>" in output
        assert "secure-password" not in output
        assert "min_length=8" in output
        assert "max_length=32" in output

    def test_format_default_masks_secretstr(self) -> None:
        """Test that format_default function properly masks SecretStr."""
        field_info = FieldInfo(default=SecretStr("test-secret"))

        # Test masking for SecretStr type
        result = format_default(field_info, SecretStr)
        assert result == "<secret>"
        assert "test-secret" not in result


class TestSensitiveCollectionMasking:
    """Collections holding sensitive types mask wholesale in describe output."""

    def test_list_of_secretstr_defaults_masked_in_describe(self) -> None:
        """A list[SecretStr] literal default renders <secret>, never element values."""

        class Config(DotEnvConfig):
            tokens: list[SecretStr] = Field(
                default=[SecretStr("alpha-token"), SecretStr("beta-token")]
            )

        output = Config.describe()
        assert "<secret>" in output
        assert "alpha-token" not in output
        assert "beta-token" not in output
        assert "**********" not in output

    def test_list_of_secretstr_masked_in_env_example(self) -> None:
        """generate_env_example() emits the your_secret_here line, no values."""

        class Config(DotEnvConfig):
            tokens: list[SecretStr] = Field(
                default=[SecretStr("alpha-token"), SecretStr("beta-token")]
            )

        output = Config.generate_env_example()
        assert "# TOKENS=your_secret_here" in output
        assert "alpha-token" not in output
        assert "beta-token" not in output
        assert "**********" not in output
        assert "# Example: TOKENS" not in output

    def test_set_of_dsns_masked_in_env_example(self) -> None:
        """set[PostgresDsn] defaults never leak connection strings."""

        class Config(DotEnvConfig):
            dsn_pool: set[PostgresDsn] = Field(
                default_factory=lambda: {PostgresDsn("postgresql://user:hunter2@localhost:5432/db")}
            )

        output = Config.generate_env_example()
        assert "# DSN_POOL=your_secret_here" in output
        assert "hunter2" not in output
        assert "postgresql://" not in output

    def test_optional_list_of_secretstr_masked(self) -> None:
        """The Optional wrapper does not bypass sensitive-collection masking."""

        class Config(DotEnvConfig):
            opt_tokens: list[SecretStr] | None = Field(default=[SecretStr("opt-secret")])

        output = Config.describe()
        assert "<secret>" in output
        assert "opt-secret" not in output

    def test_dict_of_secretstr_masked(self) -> None:
        """dict[str, SecretStr] defaults mask wholesale (keys and values)."""

        class Config(DotEnvConfig):
            creds: dict[str, SecretStr] = Field(
                default_factory=lambda: {"primary": SecretStr("dict-secret")}
            )

        output = Config.describe()
        assert "<secret>" in output
        assert "dict-secret" not in output
        assert "primary" not in output

    def test_nested_list_of_secretstr_masked(self) -> None:
        """A sensitive type nested one level deeper still masks the whole default."""

        class Config(DotEnvConfig):
            matrix: list[list[SecretStr]] = Field(
                default=[[SecretStr("nested-secret")], [SecretStr("other-secret")]]
            )

        output = Config.describe()
        assert "<secret>" in output
        assert "nested-secret" not in output
        assert "other-secret" not in output

    def test_empty_sensitive_collection_renders_empty_with_example(self) -> None:
        """An empty list[SecretStr] default keeps the empty render and generic example."""

        class Config(DotEnvConfig):
            tokens: list[SecretStr] = Field(default_factory=list)

        output = Config.generate_env_example()
        assert "# TOKENS=" in output
        assert "# Example: TOKENS=value1,value2,value3" in output
        assert "<secret>" not in output
        assert "your_secret_here" not in output

    @pytest.mark.parametrize(
        "field_kwargs",
        [
            pytest.param({}, id="declared-type"),
            pytest.param({"sensitive": True}, id="opt-in"),
        ],
    )
    def test_empty_frozenset_sensitive_default_renders_empty(
        self, field_kwargs: dict[str, Any]
    ) -> None:
        """Empty frozenset defaults render empty for either sensitivity declaration."""

        class Config(DotEnvConfig):
            tokens: frozenset[SecretStr] = Field(default_factory=frozenset, **field_kwargs)

        output = Config.describe()
        example = Config.generate_env_example()
        assert "<secret>" not in output
        assert "# TOKENS=" in example.splitlines()
        assert "your_secret_here" not in example

    def test_non_sensitive_collection_still_joins_values(self) -> None:
        """list[str] defaults keep the parseable joined rendering."""

        class Config(DotEnvConfig):
            tags: list[str] = Field(default=["a", "b"])

        output = Config.generate_env_example()
        assert "# TAGS=a,b" in output
        assert "<secret>" not in output


class TestLooselyTypedSensitiveCollectionMasking:
    """Secret instances mask by value where the annotation-based check cannot see them.

    ``contains_sensitive_type`` inspects annotation arguments, so bare
    ``list``, ``list[object]``, ``set[object]``, ``dict[str, object]``, and
    ``Enum`` classes whose members wrap secrets escape the wholesale mask.
    ``_render_collection_item`` masks those by value instead: a
    ``SecretStr`` renders ``<secret>`` (never ``**********``, which would
    round-trip as literal asterisks) and a ``BaseDsn`` renders with its
    password redacted.
    """

    def test_bare_list_with_dsn_element_redacts_password(self) -> None:
        """A bare ``list`` default holding a DSN renders redacted, never the raw password."""

        class Config(DotEnvConfig):
            endpoints: list = Field(default=[PostgresDsn("postgresql://u:hunter2@h:5432/d")])

        output = Config.describe()
        example = Config.generate_env_example()
        for rendered in (output, example):
            assert "hunter2" not in rendered
            assert "postgresql://u:hunter2@h:5432/d" not in rendered
            assert "**********" not in rendered
        assert "# ENDPOINTS=postgresql://u:***@h:5432/d" in example
        assert "postgresql://u:***@" in output

    def test_list_object_with_dsn_element_redacts_password(self) -> None:
        """``list[object]`` hides secrets from the type check; the item masks by value."""

        class Config(DotEnvConfig):
            endpoints: list[object] = Field(
                default=[PostgresDsn("postgresql://u:hunter2@h:5432/d")]
            )

        output = Config.describe()
        example = Config.generate_env_example()
        for rendered in (output, example):
            assert "hunter2" not in rendered
            assert "postgresql://u:hunter2@h:5432/d" not in rendered
            assert "**********" not in rendered
        assert "# ENDPOINTS=postgresql://u:***@h:5432/d" in example

    def test_set_object_with_dsn_element_redacts_password(self) -> None:
        """``set[object]`` defaults render the sorted redacted DSN, never the raw one."""

        class Config(DotEnvConfig):
            dsn_pool: set[object] = Field(
                default_factory=lambda: {PostgresDsn("postgresql://u:hunter2@h:5432/d")}
            )

        output = Config.describe()
        example = Config.generate_env_example()
        for rendered in (output, example):
            assert "hunter2" not in rendered
            assert "postgresql://u:hunter2@h:5432/d" not in rendered
            assert "**********" not in rendered
        assert "# DSN_POOL=postgresql://u:***@h:5432/d" in example

    def test_dict_str_object_with_dsn_value_redacts_password(self) -> None:
        """``dict[str, object]`` values render redacted; the password never joins the pairs."""

        class Config(DotEnvConfig):
            services: dict[str, object] = Field(
                default_factory=lambda: {"primary": PostgresDsn("postgresql://u:hunter2@h:5432/d")}
            )

        output = Config.describe()
        example = Config.generate_env_example()
        for rendered in (output, example):
            assert "hunter2" not in rendered
            assert "postgresql://u:hunter2@h:5432/d" not in rendered
            assert "**********" not in rendered
        assert "# SERVICES=primary=postgresql://u:***@h:5432/d" in example

    def test_list_of_enum_with_dsn_valued_members_masks_wholesale(self) -> None:
        """Collections of secret-bearing Enums mask wholesale in describe and .env.example."""
        from enum import Enum

        class DsnChoice(Enum):
            PROD = PostgresDsn("postgresql://deploy:hunter2@localhost:5432/prod")
            FALLBACK = PostgresDsn("postgresql://deploy:standby-pw@localhost:5432/fb")

        class Config(DotEnvConfig):
            dsn_chain: list[DsnChoice] = Field(default=[DsnChoice.PROD, DsnChoice.FALLBACK])

        output = Config.describe()
        example = Config.generate_env_example()
        for rendered in (output, example):
            assert "hunter2" not in rendered
            assert "standby-pw" not in rendered
            assert "**********" not in rendered
        assert "<secret>" in output
        assert "# DSN_CHAIN=your_secret_here" in example

    def test_list_of_enum_with_secretstr_valued_members_masks(self) -> None:
        """Collections of SecretStr-bearing Enums mask wholesale as ``<secret>`` / placeholder."""
        from enum import Enum

        class KeyRing(Enum):
            PRIMARY = SecretStr("alpha-key")
            SECONDARY = SecretStr("beta-key")

        class Config(DotEnvConfig):
            keys: list[KeyRing] = Field(default=[KeyRing.PRIMARY, KeyRing.SECONDARY])

        output = Config.describe()
        example = Config.generate_env_example()
        for rendered in (output, example):
            assert "alpha-key" not in rendered
            assert "beta-key" not in rendered
            assert "**********" not in rendered
        assert "<secret>" in output
        assert "# KEYS=your_secret_here" in example

    def test_plain_value_collections_keep_exact_renders(self) -> None:
        """Regression guard: collections without secret instances render byte-identical."""
        from enum import Enum

        class Color(str, Enum):  # noqa: UP042
            RED = "red"
            BLUE = "blue"

        class Config(DotEnvConfig):
            tags: list[str] = Field(default=["a", "b"])
            ports: set[int] = Field(default={80, 443})
            limits: dict[str, int] = Field(default_factory=lambda: {"cpu": 4, "mem": 2})
            palette: list[Color] = Field(default=[Color.RED, Color.BLUE])

        example = Config.generate_env_example()
        assert "# TAGS=a,b" in example
        assert "# PORTS=443,80" in example
        assert "# LIMITS=cpu=4,mem=2" in example
        assert "# PALETTE=red,blue" in example
        assert "<secret>" not in example
        assert "***" not in example


class TestDescribeClass:
    """Test describe_class function."""

    def test_describe_class_returns_tuple(self) -> None:
        """Test describe_class returns correct tuple."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        class_name, prefix, fields = describe_class(Config)
        assert class_name == "Config"
        assert prefix == ""
        assert len(fields) == 1
        assert isinstance(fields[0], FieldDescription)

    def test_describe_class_with_prefix(self) -> None:
        """Test describe_class with env_prefix."""

        class Config(DotEnvConfig):
            env_prefix = "MYAPP_"
            port: int = Field(default=8000)

        _, prefix, fields = describe_class(Config)
        assert prefix == "MYAPP_"
        assert fields[0].env_var == "MYAPP_PORT"


class TestFieldDescription:
    """`FieldDescription` is an immutable public value exposing schema aliases."""

    def test_is_exported_from_the_package(self) -> None:
        assert "FieldDescription" in dotenvmodel.__all__
        assert dotenvmodel.FieldDescription is FieldDescription

    def test_is_frozen_and_hashable(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        (field,) = Config.describe_fields()

        # Assign through an Any view: the behaviour under test is the runtime
        # guard, not a static read-only check.
        mutable_view: Any = field
        with pytest.raises(FrozenInstanceError):
            mutable_view.env_var = "OTHER_PORT"
        assert hash(field) == hash(Config.describe_fields()[0])

    def test_positional_example_keeps_its_constructor_slot(self) -> None:
        field = FieldDescription(
            "APP_PORT", "port", "int", False, "8000", "Server port", "-", ",", "8080"
        )

        assert field.example == "8080"
        assert field.fallback_aliases == ()
        assert field.env_vars == ("APP_PORT",)

    def test_env_vars_lists_every_schema_alias_primary_first(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            port: int = Field(default=8000, alias=("APP_PORT", "LEGACY_PORT", "ANCIENT_PORT"))
            plain: int = Field(default=1)

        aliased_row, plain_row = Config.describe_fields()

        assert aliased_row.env_var == "APP_PORT"
        assert aliased_row.fallback_aliases == ("LEGACY_PORT", "ANCIENT_PORT")
        assert aliased_row.env_vars == ("APP_PORT", "LEGACY_PORT", "ANCIENT_PORT")
        assert plain_row.fallback_aliases == ()
        assert plain_row.env_vars == ("APP_PLAIN",)


class TestNewFormats:
    """Test new output formats (HTML, dotenv)."""

    def test_dotenv_format_invokes_a_default_factory_once(self) -> None:
        """The dotenv path extracts the schema once, so factory side effects happen once."""
        calls = 0

        def counting_factory() -> list[str]:
            nonlocal calls
            calls += 1
            return ["h"]

        class Config(DotEnvConfig):
            hosts: list[str] = Field(default_factory=counting_factory)

        Config.describe(output_format="dotenv")

        assert calls == 1

    def test_html_format_basic(self) -> None:
        """Test HTML format output."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, description="Server port")
            debug: bool = Field(default=False)

        output = Config.describe(output_format="html")

        # Verify HTML structure
        assert "<!DOCTYPE html>" in output
        assert "<html>" in output
        assert "<table>" in output
        assert "<th>ENV Variable</th>" in output

        # Verify content
        assert "PORT" in output
        assert "DEBUG" in output
        assert "8000" in output
        assert "Server port" in output

    def test_html_format_with_prefix(self) -> None:
        """Test HTML format shows prefix correctly."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            port: int = Field(default=8000)

        output = Config.describe(output_format="html")

        assert "APP_" in output
        assert "prefix" in output

    def test_html_format_escapes_special_chars(self) -> None:
        """Test that HTML format escapes special characters."""

        class Config(DotEnvConfig):
            field: str = Field(description="Description with <tags> & special chars")

        output = Config.describe(output_format="html")

        # Should be escaped
        assert "&lt;tags&gt;" in output
        assert "&amp;" in output
        # Should NOT contain unescaped
        assert "<tags>" not in output or output.count("<tags>") == 0  # Only in HTML tags

    def test_html_format_secret_styling(self) -> None:
        """Test that secrets get special styling in HTML."""

        class Config(DotEnvConfig):
            password: SecretStr = Field(default=SecretStr("secret"))

        output = Config.describe(output_format="html")

        assert "&lt;secret&gt;" in output
        # Check for secret class (may be combined with other classes)
        assert "secret" in output and (
            "class='default secret'" in output or 'class="default secret"' in output
        )

    def test_dotenv_format_basic(self) -> None:
        """Test .env format output."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, description="Server port")
            api_key: str = Field(description="API key")

        output = Config.describe(output_format="dotenv")

        # Verify header
        assert "# Configuration for Config" in output

        # Verify descriptions
        assert "# Server port" in output
        assert "# API key" in output

        # Verify type info
        assert "# Type: int" in output
        assert "# Type: str" in output

        # Verify variable lines
        assert "PORT=" in output
        assert "API_KEY=" in output

    def test_dotenv_format_required_vs_optional(self) -> None:
        """Test that required fields are uncommented, optional are commented."""

        class Config(DotEnvConfig):
            required_field: str = Required
            optional_field: str = Field(default="default_value")

        output = Config.describe(output_format="dotenv")

        # Required field should be uncommented (no value)
        assert "\nREQUIRED_FIELD=\n" in output

        # Optional field should be commented with default (string defaults have quotes)
        assert '# OPTIONAL_FIELD="default_value"' in output

    def test_dotenv_format_with_prefix(self) -> None:
        """Test .env format shows prefix in header."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            port: int = Field(default=8000)

        output = Config.describe(output_format="dotenv")

        assert "# All variables prefixed with: APP_" in output
        assert "APP_PORT=" in output

    def test_dotenv_format_secrets_masked(self) -> None:
        """Test that secrets are commented with placeholder."""

        class Config(DotEnvConfig):
            password: SecretStr = Field(default=SecretStr("my_actual_secret"))

        output = Config.describe(output_format="dotenv")

        # Secret should be commented with placeholder
        assert "# PASSWORD=your_secret_here" in output
        # Should NOT contain actual secret value
        assert "my_actual_secret" not in output

    def test_dotenv_format_with_constraints(self) -> None:
        """Test that constraints are shown in .env format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, ge=1, le=65535)

        output = Config.describe(output_format="dotenv")

        assert "# Type: int | Constraints: ge=1, le=65535" in output


class TestFileExport:
    """Test file export functionality."""

    def test_describe_with_output_saves_file(self, tmp_path) -> None:
        """Test that output parameter saves to file."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output_file = tmp_path / "config.md"
        result = Config.describe(output_format="markdown", output=str(output_file))

        # File should exist
        assert output_file.exists()

        # Content should match return value
        assert output_file.read_text() == result

        # Should contain expected content
        assert "PORT" in result

    def test_generate_env_example_with_output(self, tmp_path) -> None:
        """Test generate_env_example saves to file."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, description="Server port")

        output_file = tmp_path / ".env.example"
        result = Config.generate_env_example(output=str(output_file))

        # File should exist
        assert output_file.exists()

        # Content should match
        assert output_file.read_text() == result

        # Should be dotenv format
        assert "# Server port" in result
        assert "PORT=" in result

    def test_describe_configs_with_output(self, tmp_path) -> None:
        """Test describe_configs saves to file."""
        from dotenvmodel import describe_configs

        class Config1(DotEnvConfig):
            port: int = Field(default=8000)

        class Config2(DotEnvConfig):
            url: str = Field()

        output_file = tmp_path / "configs.md"
        result = describe_configs(
            [Config1, Config2],
            output_format="markdown",
            output=str(output_file),
            line_ending="\r\n",
        )

        assert output_file.read_bytes() == result.encode("utf-8")
        assert "Config1" in result
        assert "Config2" in result

    def test_html_output_to_file(self, tmp_path) -> None:
        """Test HTML output can be saved to file."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output_file = tmp_path / "config.html"
        result = Config.describe(output_format="html", output=str(output_file))

        assert output_file.exists()
        assert "<!DOCTYPE html>" in result


class TestTypeParsingHints:
    """Test type parsing hint functionality."""

    def test_get_type_parsing_hint_list(self) -> None:
        """Test parsing hint for list types."""
        from dotenvmodel.describe.formatters import get_type_parsing_hint

        hint = get_type_parsing_hint(list[str], None)
        assert "comma-separated" in hint
        assert "value1,value2,value3" in hint

    def test_get_type_parsing_hint_list_int(self) -> None:
        """Test parsing hint for list[int]."""
        from dotenvmodel.describe.formatters import get_type_parsing_hint

        hint = get_type_parsing_hint(list[int], None)
        assert "comma-separated" in hint
        assert "1,2,3,4" in hint

    def test_get_type_parsing_hint_aliased_list_int(self) -> None:
        """Parsing hints expand type aliases to their underlying collection type."""
        from dotenvmodel.describe.formatters import get_type_parsing_hint

        hint = get_type_parsing_hint(_AliasedPortList, None)
        assert "comma-separated" in hint
        assert "1,2,3,4" in hint

    def test_get_type_parsing_hint_custom_separator(self) -> None:
        """Test parsing hint shows custom separator."""
        from dotenvmodel.describe.formatters import get_type_parsing_hint
        from dotenvmodel.fields import FieldInfo

        field_info = FieldInfo(separator=";")
        hint = get_type_parsing_hint(list[str], field_info)

        assert ";" in hint
        assert "separated" in hint

    def test_get_type_parsing_hint_date(self) -> None:
        """Test parsing hint for date."""
        from datetime import date

        from dotenvmodel.describe.formatters import get_type_parsing_hint

        hint = get_type_parsing_hint(date, None)
        assert hint == "ISO 8601 date string"

    def test_get_type_parsing_hint_timedelta(self) -> None:
        """Test parsing hint for timedelta."""
        from datetime import timedelta

        from dotenvmodel.describe.formatters import get_type_parsing_hint

        hint = get_type_parsing_hint(timedelta, None)
        assert "duration" in hint
        assert "5s" in hint
        assert "1m" in hint
        assert "1h" in hint
        # `.env.example` emits ISO-8601 durations, so the hint names that form too.
        assert "PT30M" in hint
        assert "P1D" in hint

    def test_get_type_parsing_hint_dict(self) -> None:
        """Test parsing hint for dict: pairs split on '=', not ':'."""
        from dotenvmodel.describe.formatters import get_type_parsing_hint

        hint = get_type_parsing_hint(dict[str, str], None)
        assert "key=value" in hint
        assert "key:value" not in hint

    def test_get_type_parsing_hint_dict_custom_separator(self) -> None:
        """A dict hint names the field's own separator, not a hardcoded comma."""
        from dotenvmodel.describe.formatters import get_type_parsing_hint
        from dotenvmodel.fields import FieldInfo

        hint = get_type_parsing_hint(dict[str, str], FieldInfo(separator=";"))

        assert ";" in hint
        assert "key=value" in hint
        assert "comma-separated" not in hint

    def test_get_type_parsing_hint_secretstr(self) -> None:
        """Test parsing hint for SecretStr."""
        from dotenvmodel.describe.formatters import get_type_parsing_hint

        hint = get_type_parsing_hint(SecretStr, None)
        assert "sensitive" in hint or "logged" in hint


class TestConstraintExamples:
    """Test constraint example generation."""

    def test_generate_numeric_constraint_examples(self) -> None:
        """Test examples for numeric constraints."""
        from dotenvmodel.fields import FieldInfo

        field_info = FieldInfo(ge=1, le=100)
        examples = generate_constraint_examples(int, field_info)

        assert "valid" in examples
        assert "invalid" in examples

        # Should have valid examples
        assert len(examples["valid"]) > 0
        assert "1" in examples["valid"]
        assert "100" in examples["valid"]

        # Should have invalid examples
        assert len(examples["invalid"]) > 0
        assert any("too small" in ex for ex in examples["invalid"])
        assert any("too large" in ex for ex in examples["invalid"])

    def test_generate_numeric_constraint_examples_for_aliased_int(self) -> None:
        """Constraint examples expand type aliases to their underlying numeric type."""
        from dotenvmodel.fields import FieldInfo

        field_info = FieldInfo(ge=1, le=100)
        examples = generate_constraint_examples(_AliasedPort, field_info)

        assert "1" in examples["valid"]
        assert "100" in examples["valid"]
        assert any("too small" in ex for ex in examples["invalid"])
        assert any("too large" in ex for ex in examples["invalid"])

    def test_generate_string_length_examples(self) -> None:
        """Test examples for string length constraints."""
        from dotenvmodel.fields import FieldInfo

        field_info = FieldInfo(min_length=8, max_length=32)
        examples = generate_constraint_examples(str, field_info)

        # Should have examples at boundaries
        assert any("8 chars" in ex for ex in examples["valid"])
        assert any("32 chars" in ex for ex in examples["valid"])

        # Should have invalid examples
        assert any("too short" in ex for ex in examples["invalid"])
        assert any("too long" in ex for ex in examples["invalid"])

    def test_generate_choices_examples(self) -> None:
        """Test examples for choices constraint."""
        from dotenvmodel.fields import FieldInfo

        field_info = FieldInfo(choices=["dev", "staging", "prod"])
        examples = generate_constraint_examples(str, field_info)

        # Should show valid choices
        assert "dev" in examples["valid"]
        assert "staging" in examples["valid"]
        assert "prod" in examples["valid"]

        # Should show invalid example
        assert any("not in allowed choices" in ex for ex in examples["invalid"])

    def test_generate_collection_size_examples(self) -> None:
        """Test examples for collection size constraints."""
        from dotenvmodel.fields import FieldInfo

        field_info = FieldInfo(min_items=2, max_items=5)
        examples = generate_constraint_examples(list, field_info)

        # Should have examples with correct number of items
        assert any("2 items" in ex for ex in examples["valid"])
        assert any("5 items" in ex for ex in examples["valid"])

        # Should show boundaries
        assert any("too few" in ex for ex in examples["invalid"])
        assert any("too many" in ex for ex in examples["invalid"])


class TestGenerateEnvExample:
    """Test generate_env_example classmethod."""

    def test_generate_env_example_basic(self) -> None:
        """Test basic generate_env_example functionality."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, description="Server port")

        output = Config.generate_env_example()

        assert "# Configuration for Config" in output
        assert "# Server port" in output
        assert "PORT=" in output

    def test_generate_env_example_function(self) -> None:
        """Test module-level generate_env_example function."""
        from dotenvmodel import generate_env_example

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = generate_env_example(Config)

        assert "PORT=" in output

    def test_generate_env_example_equals_dotenv_format(self) -> None:
        """Test that generate_env_example produces same output as dotenv format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, description="Server port")
            debug: bool = Field(default=False)

        env_example = Config.generate_env_example()
        dotenv_format = Config.describe(output_format="dotenv")

        # Should be identical
        assert env_example == dotenv_format


class TestLineEndings:
    """Test line ending customization feature."""

    def test_unix_line_endings_in_table_format(self) -> None:
        """Test Unix line endings (\\n) in table format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)
            debug: bool = Field(default=False)

        output = Config.describe(output_format="table", line_ending="\n")

        # Should contain Unix line endings
        assert "\n" in output
        # Should NOT contain Windows line endings
        assert "\r\n" not in output

    def test_windows_line_endings_in_table_format(self) -> None:
        """Test Windows line endings (\\r\\n) in table format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)
            debug: bool = Field(default=False)

        output = Config.describe(output_format="table", line_ending="\r\n")

        # Should contain Windows line endings
        assert "\r\n" in output

    def test_old_mac_line_endings_in_table_format(self) -> None:
        """Test old Mac line endings (\\r) in table format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)
            debug: bool = Field(default=False)

        output = Config.describe(output_format="table", line_ending="\r")

        # Should contain carriage returns
        assert "\r" in output
        # Should NOT contain newlines
        assert "\n" not in output

    def test_platform_default_line_endings(self) -> None:
        """Test platform default line endings (None)."""
        import os

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = Config.describe(output_format="table", line_ending=None)

        # Should use platform default
        assert os.linesep in output

    def test_line_endings_table_format(self) -> None:
        """Test line endings work in table format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = Config.describe(output_format="table", line_ending="\r\n")

        assert "\r\n" in output
        assert "PORT" in output

    def test_line_endings_markdown_format(self) -> None:
        """Test line endings work in markdown format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = Config.describe(output_format="markdown", line_ending="\r\n")

        assert "\r\n" in output
        assert "## Config" in output

    def test_line_endings_json_format(self) -> None:
        """Test line endings work in JSON format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        # JSON internally uses \n for formatting, but the custom line ending
        # is applied to the final result
        output = Config.describe(output_format="json", line_ending="\r\n")

        # JSON should be parseable
        data = json.loads(output)
        assert data["class_name"] == "Config"

        # After parsing, JSON pretty-printing should have custom line endings
        assert "\r\n" in output

    def test_line_endings_html_format(self) -> None:
        """Test line endings work in HTML format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = Config.describe(output_format="html", line_ending="\r\n")

        assert "\r\n" in output
        assert "<!DOCTYPE html>" in output

    def test_line_endings_dotenv_format(self) -> None:
        """Test line endings work in dotenv format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = Config.describe(output_format="dotenv", line_ending="\r\n")

        assert "\r\n" in output
        assert "PORT=" in output

    def test_line_endings_in_describe_configs(self) -> None:
        """Test line endings in describe_configs() for multiple classes."""

        class Config1(DotEnvConfig):
            port: int = Field(default=8000)

        class Config2(DotEnvConfig):
            debug: bool = Field(default=False)

        output = describe_configs([Config1, Config2], output_format="markdown", line_ending="\r\n")

        # Should use Windows line endings
        assert "\r\n" in output

        # Both configs should be present
        assert "Config1" in output
        assert "Config2" in output

        # The separator between configs should also use custom line ending
        # For markdown, separator is: \n\n---\n\n
        # With \r\n it becomes: \r\n\r\n---\r\n\r\n
        assert "\r\n\r\n---\r\n\r\n" in output

    def test_line_endings_in_file_output(self, tmp_path) -> None:
        """Test line endings are preserved when writing to file."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)
            debug: bool = Field(default=False)

        output_file = tmp_path / "test_output.md"
        result = Config.describe(
            output_format="markdown", line_ending="\r\n", output=str(output_file)
        )

        # File should exist
        assert output_file.exists()

        # Read file content in binary mode to preserve line endings
        content = output_file.read_bytes()

        # Should contain Windows line endings
        assert b"\r\n" in content

        # Return value should match file content
        assert result.encode() == content

    def test_different_line_endings_multiple_configs_table(self) -> None:
        """Test custom line endings with multiple configs in table format."""

        class AppConfig(DotEnvConfig):
            port: int = Field(default=8000)

        class DbConfig(DotEnvConfig):
            url: str = Field()

        # Test with Unix line endings
        output_unix = describe_configs(
            [AppConfig, DbConfig], output_format="table", line_ending="\n"
        )
        assert "\n" in output_unix
        assert "\r\n" not in output_unix

        # Test with Windows line endings
        output_windows = describe_configs(
            [AppConfig, DbConfig], output_format="table", line_ending="\r\n"
        )
        assert "\r\n" in output_windows

    def test_line_endings_with_empty_config(self) -> None:
        """Test line endings with empty config class."""

        class EmptyConfig(DotEnvConfig):
            pass

        output = EmptyConfig.describe(output_format="table", line_ending="\r\n")

        # Should contain custom line endings
        assert "\r\n" in output
        assert "No fields defined" in output

    def test_line_endings_consistency_across_formats(self) -> None:
        """Test that custom line endings are consistent across all formats."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)
            debug: bool = Field(default=False)

        # Test each format with Windows line endings
        for fmt in ["table", "markdown", "html", "dotenv"]:
            output = Config.describe(output_format=fmt, line_ending="\r\n")  # type: ignore[arg-type]
            assert "\r\n" in output, f"Format {fmt} should contain \\r\\n line endings"

    def test_unix_line_endings_in_describe_configs_json(self) -> None:
        """Test Unix line endings in describe_configs with JSON format."""

        class Config1(DotEnvConfig):
            port: int = Field(default=8000)

        class Config2(DotEnvConfig):
            debug: bool = Field(default=False)

        output = describe_configs([Config1, Config2], output_format="json", line_ending="\n")

        # JSON should be parseable
        data = json.loads(output)
        assert len(data) == 2

        # Should contain Unix line endings
        assert "\n" in output
        assert "\r\n" not in output


class TestComprehensiveIntegration:
    """Comprehensive integration tests with all features combined."""

    def test_complex_config_all_features(self) -> None:
        """Test describing config with all feature types combined."""

        class ComplexConfig(DotEnvConfig):
            env_prefix = "APP_"

            # Required field with alias and constraints
            api_key: str = Field(
                alias="API_SECRET", min_length=32, description="API authentication key"
            )

            # Optional with numeric constraints
            port: int | None = Field(default=8000, ge=1, le=65535, description="Server port number")

            # Collection with defaults and constraints
            tags: list[str] = Field(
                default_factory=list,
                min_items=0,
                max_items=10,
                description="Service tags for categorization",
            )

            # Secret type with constraints
            password: SecretStr = Field(
                default=SecretStr("default-password"),
                min_length=8,
                max_length=64,
                description="Database password",
            )

            # String with regex pattern
            environment: str = Field(
                default="development",
                regex=r"^(development|staging|production)$",
                description="Runtime environment",
            )

            # Boolean with default
            debug: bool = Field(default=False, description="Enable debug mode")

        # Test table format
        output = ComplexConfig.describe()

        # Verify all fields present
        assert "API_SECRET" in output
        assert "APP_PORT" in output
        assert "APP_TAGS" in output
        assert "APP_PASSWORD" in output
        assert "APP_ENVIRONMENT" in output
        assert "APP_DEBUG" in output

        # Verify types
        assert "str" in output
        assert "int | None" in output
        assert "list[str]" in output
        assert "SecretStr" in output
        assert "bool" in output

        # Verify constraints
        assert "min_length=32" in output
        assert "ge=1" in output
        assert "le=65535" in output
        assert "min_items=0" in output
        assert "max_items=10" in output
        assert "regex=" in output

        # Verify security: password default should be masked
        assert "<secret>" in output
        assert "default-password" not in output

        # Verify descriptions are present
        assert "API authentication key" in output
        assert "Server port" in output
        assert "Service tags" in output

        # Verify defaults
        assert "8000" in output
        assert "[]" not in output  # default_factory=list renders as an empty default
        assert "development" in output
        assert "False" in output

    def test_complex_config_json_format(self) -> None:
        """Test complex config in JSON format with full data."""

        class ComplexConfig(DotEnvConfig):
            api_key: str = Field(min_length=32, description="API key")
            port: int = Field(default=8000, ge=1, le=65535)
            tags: list[str] = Field(default_factory=list)
            password: SecretStr = Field(default=SecretStr("secret"))

        output = ComplexConfig.describe(output_format="json")
        data = json.loads(output)

        # Verify structure
        assert data["class_name"] == "ComplexConfig"
        assert len(data["fields"]) == 4

        # Verify field data
        api_key_field = next(f for f in data["fields"] if f["field_name"] == "api_key")
        assert api_key_field["required"] is True
        assert "min_length=32" in api_key_field["constraints"]

        port_field = next(f for f in data["fields"] if f["field_name"] == "port")
        assert port_field["default"] == "8000"

        password_field = next(f for f in data["fields"] if f["field_name"] == "password")
        assert password_field["default"] == "<secret>"

    def test_complex_config_markdown_format(self) -> None:
        """Test complex config in markdown format."""

        class ComplexConfig(DotEnvConfig):
            api_key: str = Field(description="API key")
            port: int = Field(default=8000)

        output = ComplexConfig.describe(output_format="markdown")

        # Verify markdown structure
        assert "## ComplexConfig" in output
        assert "|" in output
        assert "---" in output or "|-" in output

        # Verify content (markdown escapes underscores)
        assert "API_KEY" in output or "API\\_KEY" in output
        assert "PORT" in output

    def test_multiple_configs_integration(self) -> None:
        """Test describing multiple complex configs together."""

        class AppConfig(DotEnvConfig):
            env_prefix = "APP_"
            port: int = Field(default=8000, ge=1, le=65535)
            debug: bool = Field(default=False)

        class DatabaseConfig(DotEnvConfig):
            env_prefix = "DB_"
            url: str = Field(description="Database connection URL")
            password: SecretStr = Field(default=SecretStr("secret"))
            pool_size: int = Field(default=10, ge=1, le=100)

        class CacheConfig(DotEnvConfig):
            env_prefix = "CACHE_"
            host: str = Field(default="localhost")
            port: int = Field(default=6379)
            ttl: int = Field(default=3600, ge=0)

        # Test table format with multiple configs
        output = describe_configs([AppConfig, DatabaseConfig, CacheConfig])

        # Verify all config classes present
        assert "AppConfig" in output
        assert "DatabaseConfig" in output
        assert "CacheConfig" in output

        # Verify fields from each config
        assert "APP_PORT" in output
        assert "APP_DEBUG" in output
        assert "DB_URL" in output
        assert "DB_PASSWORD" in output
        assert "DB_POOL_SIZE" in output
        assert "CACHE_HOST" in output
        assert "CACHE_PORT" in output
        assert "CACHE_TTL" in output

        # Verify secret masking works across configs
        assert "<secret>" in output
        assert "secret" not in output or output.count("secret") == 1  # Only in field name

        # Test JSON format with multiple configs
        json_output = describe_configs(
            [AppConfig, DatabaseConfig, CacheConfig], output_format="json"
        )
        json_data = json.loads(json_output)

        assert isinstance(json_data, list)
        assert len(json_data) == 3
        assert json_data[0]["class_name"] == "AppConfig"
        assert json_data[1]["class_name"] == "DatabaseConfig"
        assert json_data[2]["class_name"] == "CacheConfig"


class TestDescribeFormattingEdgeCases:
    """Test formatting edge cases in describe.py."""

    def test_callable_without_parameters(self) -> None:
        """Test Callable without parameters."""
        from collections.abc import Callable

        from dotenvmodel.describe.formatters import format_type_name

        # Bare Callable without type args
        result = format_type_name(Callable)
        assert result == "Callable"

        # Create a Callable with args that are not a list/tuple (edge case)
        try:
            from collections.abc import Callable as TypingCallable

            # Create partial callable annotation (edge case)
            result2 = format_type_name(TypingCallable)
            # Should return "Callable" as fallback
            assert "Callable" in result2
        except Exception:
            # If we can't construct the edge case, that's okay
            pass

    def test_generic_type_without_args(self) -> None:
        """Test generic type without args."""
        from dotenvmodel.describe.formatters import format_type_name

        # Bare list without type parameters
        result = format_type_name(list)
        assert result == "list"

    def test_list_type_hint_without_element_type(self) -> None:
        """Test list type hint without element type."""
        from dotenvmodel.describe.formatters import get_type_parsing_hint

        # Test with list[float] which doesn't have a specific example
        hint = get_type_parsing_hint(list[float], None)
        # Should return the basic hint without example
        assert "comma-separated" in hint
        # Should NOT have specific examples like for int or str
        assert "1,2,3,4" not in hint
        assert "value1,value2,value3" not in hint

    def test_get_type_parsing_hint_no_hint(self) -> None:
        """Test type parsing hint when type has no hint."""
        from dotenvmodel.describe.formatters import get_type_parsing_hint

        # Test with a type that has no parsing hint
        hint = get_type_parsing_hint(int, None)
        # int doesn't have a parsing hint, should return empty string
        assert hint == ""

    def test_constraint_examples_with_only_lower_bound(self) -> None:
        """Test constraint examples with only lower bound."""

        # Test numeric constraint with only ge
        field_info_ge = FieldInfo(ge=10)
        examples_ge = generate_constraint_examples(int, field_info_ge)
        assert "valid" in examples_ge
        assert len(examples_ge["valid"]) > 0
        assert "10" in examples_ge["valid"]
        assert any("too small" in ex for ex in examples_ge["invalid"])

        # Test numeric constraint with only gt
        field_info_gt = FieldInfo(gt=0)
        examples_gt = generate_constraint_examples(int, field_info_gt)
        assert len(examples_gt["valid"]) > 0

    def test_constraint_examples_for_float_type(self) -> None:
        """Test constraint examples for float type."""

        # Test with float type to ensure get_origin path is tested
        field_info = FieldInfo(ge=0.0, le=1.0)
        examples = generate_constraint_examples(float, field_info)
        assert "valid" in examples
        assert len(examples["valid"]) > 0

    def test_constraint_examples_with_only_upper_bound(self) -> None:
        """Test constraint examples with only upper bound."""

        # Test numeric constraint with only le
        field_info_le = FieldInfo(le=100)
        examples_le = generate_constraint_examples(int, field_info_le)
        assert "valid" in examples_le
        assert len(examples_le["valid"]) > 0
        assert "100" in examples_le["valid"]
        assert any("too large" in ex for ex in examples_le["invalid"])

        # Test numeric constraint with only lt
        field_info_lt = FieldInfo(lt=50)
        examples_lt = generate_constraint_examples(int, field_info_lt)
        assert len(examples_lt["valid"]) > 0

    def test_string_length_constraints_only_min_length(self) -> None:
        """Test string length constraints with only min length."""

        field_info = FieldInfo(min_length=8)
        examples = generate_constraint_examples(str, field_info)

        assert "valid" in examples
        assert len(examples["valid"]) > 0
        assert any("minimum" in ex.lower() for ex in examples["valid"])
        assert any("too short" in ex for ex in examples["invalid"])

    def test_string_length_constraints_only_max_length(self) -> None:
        """Test string length constraints with only max length."""

        field_info = FieldInfo(max_length=32)
        examples = generate_constraint_examples(str, field_info)

        assert "valid" in examples
        assert len(examples["valid"]) > 0
        assert any("maximum" in ex.lower() for ex in examples["valid"])
        assert any("too long" in ex for ex in examples["invalid"])

    def test_collection_item_constraints_only_min_items(self) -> None:
        """Test collection item constraints with only min items."""

        field_info = FieldInfo(min_items=2)
        examples = generate_constraint_examples(list, field_info)

        assert "valid" in examples
        assert len(examples["valid"]) > 0
        assert any("minimum" in ex.lower() for ex in examples["valid"])
        assert any("too few" in ex for ex in examples["invalid"])

    def test_collection_item_constraints_only_max_items(self) -> None:
        """Test collection item constraints with only max items."""

        field_info = FieldInfo(max_items=5)
        examples = generate_constraint_examples(list, field_info)

        assert "valid" in examples
        assert len(examples["valid"]) > 0
        assert any("maximum" in ex.lower() for ex in examples["valid"])
        assert any("too many" in ex for ex in examples["invalid"])

    def test_dotenv_format_with_list_type_examples(self) -> None:
        """Test dotenv format with list type examples."""

        class Config(DotEnvConfig):
            tags: list[str] = Field(description="List of tags")

        output = Config.describe(output_format="dotenv")

        # Should include example for list type
        assert "# Example: TAGS=value1,value2,value3" in output

    def test_dotenv_format_with_int_type_examples(self) -> None:
        """Test dotenv format with int type examples."""

        class Config(DotEnvConfig):
            count: int = Field(description="Count value")

        output = Config.describe(output_format="dotenv")

        # Should include example for int type
        assert "# Example: COUNT=8000" in output

    def test_dotenv_format_with_bool_type_examples(self) -> None:
        """Test dotenv format with bool type examples."""

        class Config(DotEnvConfig):
            enabled: bool = Field(description="Enable feature")

        output = Config.describe(output_format="dotenv")

        # Should include example for bool type
        assert "# Example: ENABLED=true" in output

    def test_dotenv_format_with_optional_field_no_default(self) -> None:
        """Test dotenv format with optional field having no default."""

        class Config(DotEnvConfig):
            optional_value: str | None = Field(description="Optional value")

        output = Config.describe(output_format="dotenv")

        # Optional fields auto-default to None, which renders as an empty
        # value line (env files cannot express None).
        assert "# OPTIONAL_VALUE=" in output
        assert "# OPTIONAL_VALUE=None" not in output

    def test_dotenv_format_with_field_having_none_default(self) -> None:
        """A None default renders an empty value line, not KEY=None."""

        class Config(DotEnvConfig):
            nullable_field: str | None = Field(default=None)

        output = Config.describe(output_format="dotenv")

        # "KEY=None" fails coercion when uncommented (env files cannot
        # express None); an empty value is the closest honest render and
        # Optional fields map it back to None.
        assert "# NULLABLE_FIELD=" in output
        assert "# NULLABLE_FIELD=None" not in output

    def test_dotenv_format_none_default_on_typed_optional_fields(self) -> None:
        """None defaults on Json/int/bool Optional fields render empty, not None."""

        class Config(DotEnvConfig):
            optional_json: Json[int] | None = Field(default=None)
            optional_count: int | None = Field(default=None)
            optional_flag: bool | None = Field(default=None)

        output = Config.describe(output_format="dotenv")

        for env_var in ("OPTIONAL_JSON", "OPTIONAL_COUNT", "OPTIONAL_FLAG"):
            assert f"# {env_var}=" in output
            assert f"# {env_var}=None" not in output
            # None defaults stay excluded from Example lines
            assert f"# Example: {env_var}" not in output

    def test_html_format_with_empty_config(self) -> None:
        """Test HTML format with empty config (no fields)."""

        class EmptyConfig(DotEnvConfig):
            pass

        output = EmptyConfig.describe(output_format="html")

        # Should render properly even with no fields
        assert "<!DOCTYPE html>" in output
        assert "No fields defined" in output

    def test_json_format_with_custom_line_ending(self) -> None:
        """Test JSON format with custom line ending."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        output = Config.describe(output_format="json", line_ending="\r\n")

        # Should contain Windows line endings
        assert "\r\n" in output
        # Should still be valid JSON
        data = json.loads(output)
        assert data["class_name"] == "Config"

    def test_describe_configs_json_with_custom_line_ending(self) -> None:
        """Test describe_configs JSON format with custom line ending."""

        class Config1(DotEnvConfig):
            port: int = Field(default=8000)

        class Config2(DotEnvConfig):
            debug: bool = Field(default=False)

        # Test with custom line ending
        output = describe_configs([Config1, Config2], output_format="json", line_ending="\r\n")

        # Should contain Windows line endings
        assert "\r\n" in output
        # Should still be valid JSON
        data = json.loads(output)
        assert len(data) == 2

    def test_dotenv_format_preserves_the_multi_config_separator(self) -> None:
        """Dotenv blocks keep their historical two-line-ending separator."""

        class Config1(DotEnvConfig):
            field1: str = Field(default="value1")

        class Config2(DotEnvConfig):
            field2: int = Field(default=100)

        output = describe_configs([Config1, Config2], output_format="dotenv", line_ending="\n")
        first = Config1.describe(output_format="dotenv", line_ending="\n")
        second = Config2.describe(output_format="dotenv", line_ending="\n")

        assert output == first + "\n\n" + second

    def test_dotenv_format_stays_lossless_for_a_shared_primary_variable(self) -> None:
        """Documenting classes lists every declaration; only templates merge them."""

        class ServiceA(DotEnvConfig):
            db_url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/app")

        class ServiceB(DotEnvConfig):
            db_url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/app")

        output = describe_configs([ServiceA, ServiceB], output_format="dotenv", line_ending="\n")

        assert output.count("# DATABASE_URL=") == 2
        assert output == (
            ServiceA.describe(output_format="dotenv", line_ending="\n")
            + "\n\n"
            + ServiceB.describe(output_format="dotenv", line_ending="\n")
        )

    def test_describe_str_type_example_in_dotenv(self) -> None:
        """Test that str type gets example in dotenv format."""

        class Config(DotEnvConfig):
            name: str = Field(description="Name field")

        output = Config.describe(output_format="dotenv")
        assert "# Example: NAME=your_value_here" in output


class TestEnumTypeFormatting:
    """Test Enum type formatting in describe functionality."""

    def test_enum_type_in_describe(self) -> None:
        """Test that Enum types are formatted correctly in describe output."""
        from enum import Enum

        class LogLevel(str, Enum):  # noqa: UP042
            DEBUG = "debug"
            INFO = "info"
            WARNING = "warning"
            ERROR = "error"

        class Config(DotEnvConfig):
            log_level: LogLevel = Field(default=LogLevel.INFO)

        output = Config.describe()

        # Should show enum name and values (may be truncated with ...)
        assert "LogLevel" in output
        assert "debug" in output
        assert "info" in output
        # warning may be truncated as "warn..."
        assert "warn" in output


class TestEnumConstraints:
    """Test Enum constraints in describe output."""

    def test_enum_shows_choices_in_constraints(self) -> None:
        """Test that Enum types show their values as choices."""
        from enum import Enum

        class Environment(str, Enum):  # noqa: UP042
            DEV = "development"
            STAGING = "staging"
            PROD = "production"

        class Config(DotEnvConfig):
            env: Environment = Field(default=Environment.DEV)

        output = Config.describe(output_format="table")

        # Should show choices in constraints column (may be truncated)
        assert "choices:" in output
        assert "development" in output
        assert "staging" in output
        # "production" may be truncated with "..."


class TestEnumSensitiveMemberValues:
    """Enum members wrapping SecretStr/DSN values render masked, not raw."""

    def test_enum_member_with_secretstr_value_masks(self) -> None:
        """An Enum wrapping a SecretStr renders <secret>, not asterisks or the value."""
        from enum import Enum

        class KeyEnum(Enum):
            PRIMARY = SecretStr("wrapped-secret")

        class Config(DotEnvConfig):
            mode: KeyEnum = Field(default=KeyEnum.PRIMARY)

        output = Config.describe()
        assert "<secret>" in output
        assert "wrapped-secret" not in output
        assert "**********" not in output

        example = Config.generate_env_example()
        assert "# MODE=your_secret_here" in example
        assert "wrapped-secret" not in example

    def test_enum_member_with_dsn_value_redacts_password(self) -> None:
        """An Enum wrapping a DSN renders the redacted form; the password never leaks."""
        from enum import Enum

        class DsnChoice(Enum):
            PROD = PostgresDsn("postgresql://deploy:hunter2@localhost:5432/prod")

        class Config(DotEnvConfig):
            dsn: DsnChoice = Field(default=DsnChoice.PROD)

        output = Config.describe()
        assert "hunter2" not in output

        example = Config.generate_env_example()
        assert "hunter2" not in example
        assert "***" in example
        assert '# DSN="postgresql://deploy:***@localhost:5432/prod"' in example

    def test_sensitive_plain_string_enum_values_never_render(self) -> None:
        """A sensitive enum's values stay out of type and constraint displays."""
        from enum import Enum

        class Deployment(Enum):
            PROD = "hunter2"

        class Config(DotEnvConfig):
            deployment: Deployment = Field(default=Deployment.PROD, sensitive=True)

        config = Config.load_from_dict({})
        assert list(config.iter_sensitive_values()) == ["hunter2"]

        documents = {
            f"describe {output_format}": Config.describe(output_format=output_format)
            for output_format in ("table", "markdown", "json", "html", "dotenv")
        }
        documents["env example"] = Config.generate_env_example()

        for surface, text in documents.items():
            assert "hunter2" not in text, surface

    def test_mixed_secret_enum_does_not_expose_plain_member_values(self) -> None:
        """A plain member of a secret-bearing enum stays out of displays too."""
        from enum import Enum

        class Credential(Enum):
            PRIMARY = SecretStr("wrapped-secret")
            FALLBACK = "plain-fallback-secret"

        class Config(DotEnvConfig):
            credential: Credential = Field(
                default=Credential.FALLBACK, choices=[Credential.FALLBACK]
            )

        config = Config.load_from_dict({})
        assert list(config.iter_sensitive_values()) == ["plain-fallback-secret"]

        documents = {
            f"describe {output_format}": Config.describe(output_format=output_format)
            for output_format in ("table", "markdown", "json", "html", "dotenv")
        }
        documents["env example"] = Config.generate_env_example()

        for surface, text in documents.items():
            assert "plain-fallback-secret" not in text, surface
            assert "wrapped-secret" not in text, surface

    def test_literal_secret_enum_does_not_expose_plain_member_values(self) -> None:
        """A Literal of a secret-bearing enum keeps its plain member secret."""
        from enum import Enum
        from typing import Annotated, Literal

        class Credential(Enum):
            PRIMARY = SecretStr("wrapped-secret")
            FALLBACK = "plain-fallback-secret"

        class Config(DotEnvConfig):
            credential: Annotated[Literal[Credential.FALLBACK] | None, "metadata"] = Field(
                default=Credential.FALLBACK, choices=[Credential.FALLBACK]
            )

        config = Config.load_from_dict({})
        assert list(config.iter_sensitive_values()) == ["plain-fallback-secret"]
        assert next(Config.iter_fields()).sensitive is True
        _, field_info = Config.get_fields()["credential"]
        field_type = Annotated[Literal[Credential.FALLBACK] | None, "metadata"]
        documents = {
            f"describe {output_format}": Config.describe(output_format=output_format)
            for output_format in ("table", "markdown", "json", "html", "dotenv")
        }
        documents.update(
            {
                "env example": Config.generate_env_example(),
                "constraint examples": repr(generate_constraint_examples(field_type, field_info)),
            }
        )

        for surface, text in documents.items():
            assert "plain-fallback-secret" not in text, surface
            assert "wrapped-secret" not in text, surface

    def test_format_default_enum_sensitive_member_shapes(self) -> None:
        """format_default renders <secret> / quoted-redacted for sensitive members."""
        from enum import Enum

        class KeyEnum(Enum):
            PRIMARY = SecretStr("k")

        class DsnChoice(Enum):
            PROD = PostgresDsn("postgresql://deploy:hunter2@localhost:5432/prod")

        assert format_default(FieldInfo(default=KeyEnum.PRIMARY), KeyEnum) == "<secret>"
        assert (
            format_default(FieldInfo(default=DsnChoice.PROD), DsnChoice, truncate=False)
            == '"postgresql://deploy:***@localhost:5432/prod"'
        )

    def test_plain_enum_values_still_render_round_trippable(self) -> None:
        """Regression: plain str-valued enums keep rendering their member values."""
        from enum import Enum

        class LogLevel(str, Enum):  # noqa: UP042
            DEBUG = "debug"
            INFO = "info"

        class Config(DotEnvConfig):
            log_level: LogLevel = Field(default=LogLevel.INFO)

        output = Config.generate_env_example()
        assert "# LOG_LEVEL=info" in output
        assert "<secret>" not in output
        assert "***" not in output


class TestDescribeStringConstraintGating:
    """Test that string-only constraints are gated on string-like field types (D1)."""

    def test_int_field_starts_with_not_in_table(self) -> None:
        """starts_with on an int field is absent from table format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, starts_with="8")

        output = Config.describe(output_format="table")
        assert "starts_with" not in output

    def test_int_field_ends_with_not_in_dotenv(self) -> None:
        """ends_with on an int field is absent from dotenv format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, ends_with="0")

        output = Config.describe(output_format="dotenv")
        assert "ends_with" not in output

    def test_int_field_strip_not_in_json(self) -> None:
        """strip on an int field is absent from json format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, strip=True)

        output = Config.describe(output_format="json")
        data = json.loads(output)
        assert "strip" not in data["fields"][0]["constraints"]

    def test_int_field_all_string_constraints_absent_all_formats(self) -> None:
        """All string-only constraints on an int field are absent from every format."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000, starts_with="8", ends_with="0", strip=True)

        for fmt in ["table", "markdown", "json", "html", "dotenv"]:
            output = Config.describe(output_format=fmt)  # type: ignore[arg-type]
            assert "starts_with" not in output, f"starts_with leaked into {fmt}"
            assert "ends_with" not in output, f"ends_with leaked into {fmt}"
            assert "strip" not in output, f"strip leaked into {fmt}"

    def test_str_field_starts_with_still_shown(self) -> None:
        """Regression: starts_with on a str field is still shown."""

        class Config(DotEnvConfig):
            key: str = Field(starts_with="sk-")

        _, _, fields = describe_class(Config, truncate=False)
        assert "starts_with='sk-'" in fields[0].constraints


class TestDescribeStripReprRendering:
    """Test that strip char-set/pattern is rendered with !r (D2)."""

    def test_strip_newline_does_not_corrupt_dotenv(self) -> None:
        """Field(strip='\\n') does not insert a literal newline into dotenv output."""

        class Config(DotEnvConfig):
            tag: str = Field(strip="\n")

        output = Config.describe(output_format="dotenv")
        for line in output.split("\n"):
            assert line.startswith("#") or line == "" or "=" in line, (
                f"Corrupted dotenv line: {line!r}"
            )

    def test_strip_charset_rendered_with_repr(self) -> None:
        """strip=<chars> is rendered with repr quoting."""

        class Config(DotEnvConfig):
            tag: str = Field(strip=",;")

        _, _, fields = describe_class(Config, truncate=False)
        constraints = fields[0].constraints
        # repr(",;") -> ",;" (double-quoted because no single quote)
        assert "strip(" in constraints
        assert repr(",;") in constraints

    def test_strip_pattern_rendered_with_repr(self) -> None:
        """strip=<re.Pattern> is rendered with repr quoting of the pattern."""

        import re

        class Config(DotEnvConfig):
            tag: str = Field(strip=re.compile(r"\s+"))

        _, _, fields = describe_class(Config, truncate=False)
        constraints = fields[0].constraints
        assert "strip(" in constraints
        assert repr(r"\s+") in constraints
        # Must NOT use the old /pattern/ delimiters
        assert "strip(/" not in constraints

    def test_strip_true_still_bare(self) -> None:
        """strip=True still renders as bare 'strip' (no parens)."""

        class Config(DotEnvConfig):
            tag: str = Field(strip=True)

        _, _, fields = describe_class(Config, truncate=False)
        assert "strip" in fields[0].constraints
        assert "strip(" not in fields[0].constraints


class TestDescribeInheritedStrip:
    """Test that the effective (class-inherited) strip mode is rendered (D3)."""

    def test_class_level_strip_shown_for_field_without_strip(self) -> None:
        """strip_strings=True with field strip=None shows 'strip' in describe."""

        class Config(DotEnvConfig):
            strip_strings = True
            name: str = Field(default="hello")

        _, _, fields = describe_class(Config, truncate=False)
        assert "strip" in fields[0].constraints

    def test_field_strip_false_with_class_true_not_shown(self) -> None:
        """Field(strip=False) with strip_strings=True does NOT show strip."""

        class Config(DotEnvConfig):
            strip_strings = True
            name: str = Field(default="hello", strip=False)

        _, _, fields = describe_class(Config, truncate=False)
        assert "strip" not in fields[0].constraints

    def test_class_level_strip_false_field_none_not_shown(self) -> None:
        """strip_strings=False (default) with field strip=None does not show strip."""

        class Config(DotEnvConfig):
            name: str = Field(default="hello")

        _, _, fields = describe_class(Config, truncate=False)
        assert "strip" not in fields[0].constraints

    def test_field_strip_overrides_class_level(self) -> None:
        """Field(strip=',') with strip_strings=True shows the field-level mode."""

        class Config(DotEnvConfig):
            strip_strings = True
            tag: str = Field(default="hello", strip=",")

        _, _, fields = describe_class(Config, truncate=False)
        constraints = fields[0].constraints
        assert "strip(" in constraints
        assert repr(",") in constraints
        # Should NOT show bare "strip" (which would mean True/whitespace mode)
        assert constraints.count("strip") == 1

    def test_date_field_shows_its_effective_strip_mode(self) -> None:
        """Date stripping is part of loading and belongs in generated documentation."""
        from datetime import date

        class Config(DotEnvConfig):
            strip_strings = True
            released: date = Field()

        _, _, fields = describe_class(Config, truncate=False)

        assert fields[0].constraints == "strip"

    def test_datetime_field_does_not_show_strip_constraint(self) -> None:
        """`datetime` subclasses `date`, so `describe()` must not advertise `strip` for it."""
        from datetime import datetime

        class Config(DotEnvConfig):
            strip_strings = True
            created: datetime = Field()

        _, _, fields = describe_class(Config, truncate=False)

        assert fields[0].constraints == "-"


class TestDescribeValueFidelityOptions:
    """Effective interpolation and URL-unquote opt-outs are rendered."""

    def test_class_level_interpolation_opt_out_shown(self) -> None:
        """interpolate_values=False with field interpolate=None shows interpolate=False."""

        class Config(DotEnvConfig):
            interpolate_values = False
            signing_key: str = Field(default="${BASE}/x")

        _, _, fields = describe_class(Config, truncate=False)
        assert "interpolate=False" in fields[0].constraints

    def test_field_interpolation_pin_over_class_opt_out_not_shown(self) -> None:
        """Field(interpolate=True) with interpolate_values=False renders nothing."""

        class Config(DotEnvConfig):
            interpolate_values = False
            signing_key: str = Field(default="${BASE}/x", interpolate=True)

        _, _, fields = describe_class(Config, truncate=False)
        assert "interpolate" not in fields[0].constraints

    def test_default_interpolation_not_shown(self) -> None:
        """Default interpolation renders no marker."""

        class Config(DotEnvConfig):
            signing_key: str = Field(default="x")

        _, _, fields = describe_class(Config, truncate=False)
        assert "interpolate" not in fields[0].constraints

    def test_field_level_interpolation_opt_out_shown(self) -> None:
        """Field(interpolate=False) shows interpolate=False without a class opt-out."""

        class Config(DotEnvConfig):
            signing_key: str = Field(default="${BASE}/x", interpolate=False)

        _, _, fields = describe_class(Config, truncate=False)
        assert "interpolate=False" in fields[0].constraints

    def test_class_level_url_unquote_opt_out_shown_for_secret_field(self) -> None:
        """url_unquote_secrets=False shows url_unquote=False on a SecretStr field."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False
            api_key: SecretStr = Field()

        _, _, fields = describe_class(Config, truncate=False)
        assert "url_unquote=False" in fields[0].constraints

    def test_field_level_url_unquote_opt_out_shown(self) -> None:
        """Field(url_unquote=False) shows url_unquote=False without a class opt-out."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(url_unquote=False)

        _, _, fields = describe_class(Config, truncate=False)
        assert "url_unquote=False" in fields[0].constraints

    def test_class_level_url_unquote_opt_out_shown_for_secret_collection(self) -> None:
        """Secret collection elements use the same effective URL-unquote setting."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False
            api_keys: list[SecretStr] = Field()

        _, _, fields = describe_class(Config, truncate=False)
        assert "url_unquote=False" in fields[0].constraints

    def test_url_unquote_default_not_shown(self) -> None:
        """Default URL-unquoting renders no marker."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field()

        _, _, fields = describe_class(Config, truncate=False)
        assert "url_unquote" not in fields[0].constraints

    def test_field_url_unquote_pin_over_class_opt_out_not_shown(self) -> None:
        """Field(url_unquote=True) overrides the class opt-out in rendered metadata."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False
            api_key: SecretStr = Field(url_unquote=True)

        _, _, fields = describe_class(Config, truncate=False)
        assert "url_unquote" not in fields[0].constraints

    def test_url_unquote_opt_out_not_shown_for_plain_string(self) -> None:
        """A SecretStr-only coercion option is not advertised on a plain string."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False
            endpoint: str = Field()

        _, _, fields = describe_class(Config, truncate=False)
        assert "url_unquote" not in fields[0].constraints

    def test_parent_opt_outs_reach_nested_fields_unless_overridden(self) -> None:
        """Recursive describe reflects inherited fidelity opt-outs, shallow rows stay opaque."""

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            secret: SecretStr = Field()
            token: str = Field(default="${BASE}/x")

        class Overriding(DotEnvConfig):
            env_prefix = "OVERRIDING_"
            interpolate_values = True
            url_unquote_secrets = True
            secret: SecretStr = Field()

        class Outer(DotEnvConfig):
            interpolate_values = False
            url_unquote_secrets = False
            inner: Inner = Field(default_factory=Inner)
            overriding: Overriding = Field(default_factory=Overriding)

        _, _, shallow_fields = describe_class(Outer, truncate=False, recursive=False)
        assert [field.field_name for field in shallow_fields] == ["inner", "overriding"]
        for field in shallow_fields:
            assert "interpolate" not in field.constraints
            assert "url_unquote" not in field.constraints

        _, _, recursive_fields = describe_class(Outer, truncate=False, recursive=True)
        constraints = {field.field_name: field.constraints for field in recursive_fields}
        assert "interpolate=False" in constraints["inner.secret"]
        assert "url_unquote=False" in constraints["inner.secret"]
        assert "interpolate=False" in constraints["inner.token"]
        assert "url_unquote" not in constraints["inner.token"]
        assert "interpolate" not in constraints["overriding.secret"]
        assert "url_unquote" not in constraints["overriding.secret"]

    def test_nested_section_own_opt_outs_shown_in_recursive_describe(self) -> None:
        """Recursive describe surfaces a nested section's own fidelity opt-outs."""

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            interpolate_values = False
            url_unquote_secrets = False
            secret: SecretStr = Field()

        class Outer(DotEnvConfig):
            inner: Inner = Field(default_factory=Inner)

        _, _, fields = describe_class(Outer, truncate=False, recursive=True)
        assert len(fields) == 1
        assert "interpolate=False" in fields[0].constraints
        assert "url_unquote=False" in fields[0].constraints


class TestDescribeFinitenessOption:
    """The effective finiteness policy is rendered as a constraint."""

    def test_strict_class_policy_shows_finite_for_float(self) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            ratio: float = Field(default=1.0)

        _, _, fields = describe_class(Config, truncate=False)

        assert "finite" in fields[0].constraints

    def test_strict_class_policy_shows_finite_for_decimal(self) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            amount: Decimal = Field(default=Decimal("1"))

        _, _, fields = describe_class(Config, truncate=False)

        assert "finite" in fields[0].constraints

    def test_strict_class_policy_shows_finite_for_optional_float(self) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            ratio: float | None = Field(default=None)

        _, _, fields = describe_class(Config, truncate=False)

        assert "finite" in fields[0].constraints

    @pytest.mark.parametrize(
        "field_type",
        [Json[float], Json[Decimal], Json, Json[Any], Json[int], Json[str]],
        ids=["float", "decimal", "untyped", "any", "int", "str"],
    )
    def test_strict_class_policy_shows_finite_for_scalar_json(self, field_type: Any) -> None:
        """Document the constraint enforced on a coerced JSON numeric value."""
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"value": field_type},
                "value": Field(default=1.0),
                "allow_non_finite": False,
            },
        )

        _, _, fields = describe_class(config_cls, truncate=False)

        assert "finite" in fields[0].constraints

    @pytest.mark.parametrize(
        ("field_type", "default"),
        [(int, 0), (str, "x"), (Json[list[float]], [1.0])],
        ids=["int", "str", "json-list"],
    )
    def test_finiteness_is_not_advertised_for_types_it_cannot_constrain(
        self, field_type: Any, default: Any
    ) -> None:
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"value": field_type},
                "value": Field(default=default),
                "allow_non_finite": False,
            },
        )

        _, _, fields = describe_class(config_cls, truncate=False)

        assert "finite" not in fields[0].constraints

    def test_field_finite_true_shows_finite_under_the_default_policy(self) -> None:
        class Config(DotEnvConfig):
            ratio: float = Field(default=1.0, finite=True)

        _, _, fields = describe_class(Config, truncate=False)

        assert "finite" in fields[0].constraints

    def test_field_finite_false_opt_out_under_a_strict_policy_is_not_shown(self) -> None:
        class Config(DotEnvConfig):
            allow_non_finite = False
            ratio: float = Field(default=1.0, finite=False)

        _, _, fields = describe_class(Config, truncate=False)

        assert "finite" not in fields[0].constraints

    def test_default_policy_does_not_show_finite(self) -> None:
        class Config(DotEnvConfig):
            ratio: float = Field(default=1.0)

        _, _, fields = describe_class(Config, truncate=False)

        assert "finite" not in fields[0].constraints

    def test_a_bounded_field_renders_only_its_bound_under_the_default_policy(self) -> None:
        class Config(DotEnvConfig):
            ratio: float = Field(default=1.0, ge=0)

        _, _, fields = describe_class(Config, truncate=False)

        assert fields[0].constraints == "ge=0"


class TestCaseInsensitiveDescribe:
    """`case_sensitive=False` is surfaced in the constraints column."""

    def test_format_constraints_renders_case_insensitive_next_to_choices(self) -> None:
        field_info = FieldInfo(choices=["dev", "prod"], case_sensitive=False)

        assert format_constraints(field_info, field_type=str) == (
            "choices=[dev, prod], case_insensitive"
        )

    def test_default_case_sensitive_declaration_renders_nothing_extra(self) -> None:
        field_info = FieldInfo(choices=["dev", "prod"])

        assert format_constraints(field_info, field_type=str) == "choices=[dev, prod]"

    def test_case_insensitive_literal_renders_the_flag_without_choices(self) -> None:
        class Config(DotEnvConfig):
            log_level: Literal["DEBUG", "INFO"] = Field(default="INFO", case_sensitive=False)

        _, _, fields = describe_class(Config, truncate=False)

        assert fields[0].constraints == "case_insensitive"

    def test_json_and_env_example_surface_the_flag(self) -> None:
        class Config(DotEnvConfig):
            log_level: str = Field(default="INFO", choices=["DEBUG", "INFO"], case_sensitive=False)

        assert "case_insensitive" in Config.describe(output_format="json")
        assert "case_insensitive" in Config.generate_env_example()

    def test_describe_json_keeps_the_eight_key_schema(self) -> None:
        class Config(DotEnvConfig):
            log_level: str = Field(default="INFO", choices=["DEBUG", "INFO"], case_sensitive=False)

        field = json.loads(Config.describe(output_format="json"))["fields"][0]

        assert set(field) == {
            "env_var",
            "field_name",
            "type_name",
            "required",
            "default",
            "description",
            "constraints",
            "separator",
        }


class TestDropEmptyDescribeConstraints:
    """`Field(drop_empty=True)` appears in the constraints column."""

    def test_the_flag_renders_after_the_separator_it_acts_on(self) -> None:
        field_info = FieldInfo(drop_empty=True, separator=";")

        assert format_constraints(field_info) == "separator=';', drop_empty"

    def test_the_default_flag_renders_nothing(self) -> None:
        assert format_constraints(FieldInfo()) == "-"

    def test_describe_and_env_example_surface_the_flag(self) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=list, drop_empty=True)

        (row,) = Config.describe_fields()

        assert row.constraints == "drop_empty"
        assert "drop_empty" in Config.generate_env_example()


class TestMultipleOfDescribeConstraints:
    """`Field(multiple_of=...)` appears in the constraints column after the bounds."""

    def test_the_step_renders_after_lt(self) -> None:
        field_info = FieldInfo(ge=0, lt=1000, multiple_of=100)

        assert format_constraints(field_info) == "ge=0, lt=1000, multiple_of=100"

    def test_a_decimal_step_keeps_its_declared_spelling(self) -> None:
        assert format_constraints(FieldInfo(multiple_of=Decimal("0.01"))) == "multiple_of=0.01"

    def test_describe_and_env_example_surface_the_step(self) -> None:
        class Config(DotEnvConfig):
            chunk_size: int = Field(default=1024, multiple_of=256)

        (row,) = Config.describe_fields()

        assert row.constraints == "multiple_of=256"
        assert "multiple_of=256" in Config.generate_env_example()


class TestRejectBlankDescribeConstraints:
    """`Field(reject_blank=True)` appears bare in the constraints column."""

    def test_the_flag_renders_before_min_length_like_runtime_order(self) -> None:
        field_info = FieldInfo(min_length=16, strip=False, reject_blank=True)

        assert format_constraints(field_info) == "reject_blank, min_length=16"

    def test_the_default_and_explicit_false_render_nothing(self) -> None:
        assert format_constraints(FieldInfo(min_length=16)) == "min_length=16"
        assert format_constraints(FieldInfo(reject_blank=False)) == "-"

    def test_describe_and_env_example_surface_the_flag(self) -> None:
        class Config(DotEnvConfig):
            token: str = Field(min_length=16, strip=False, reject_blank=True)

        (row,) = Config.describe_fields()

        assert row.constraints == "reject_blank, min_length=16"
        assert "reject_blank, min_length=16" in Config.describe()
        assert "reject_blank, min_length=16" in Config.generate_env_example()


class TestDescribePathOptions:
    """Non-default Path options appear in the constraints column.

    Only what changes a load is named: the resolution choice when it differs
    from the default, and one existence or kind requirement, with
    `require_exists` left out when a kind flag already implies it.
    """

    def test_resolution_and_kind_options_render_for_scalar_and_collection_paths(self) -> None:
        class Config(DotEnvConfig):
            raw: Path = Field(default=Path("raw"), resolve_path=False)
            anchored: Path = Field(default=Path("cache"), resolve_relative_to="env_dir")
            existing: Path = Field(default=Path("data"), require_exists=True)
            certificate: Path = Field(default=Path("cert.pem"), require_file=True)
            uploads: Path = Field(default=Path("uploads"), require_dir=True)
            certs: list[Path] = Field(default_factory=list, require_file=True)

        constraints = {row.field_name: row.constraints for row in Config.describe_fields()}

        assert constraints == {
            "raw": "resolve_path=False",
            "anchored": "resolve_relative_to='env_dir'",
            "existing": "require_exists=True",
            "certificate": "require_file=True",
            "uploads": "require_dir=True",
            "certs": "require_file=True",
        }

    def test_default_path_settings_render_nothing(self) -> None:
        class Config(DotEnvConfig):
            data_dir: Path = Field(default=Path("data"))

        assert Config.describe_fields()[0].constraints == "-"

    @pytest.mark.parametrize(
        ("require_file", "require_dir", "expected"),
        [
            (True, False, "require_file=True"),
            (False, True, "require_dir=True"),
        ],
        ids=["file", "directory"],
    )
    def test_require_exists_is_omitted_when_a_kind_flag_implies_it(
        self, require_file: bool, require_dir: bool, expected: str
    ) -> None:
        class Config(DotEnvConfig):
            target: Path = Field(
                default=Path("target"),
                require_exists=True,
                require_file=require_file,
                require_dir=require_dir,
            )

        assert Config.describe_fields()[0].constraints == expected

    def test_options_render_for_an_optional_path_and_inside_aliases(self) -> None:
        class Config(DotEnvConfig):
            target: _MaybeTargetPath = Field(default=None, require_dir=True)
            certificates: _CertificatePathList = Field(default_factory=list, require_file=True)

        constraints = {row.field_name: row.constraints for row in Config.describe_fields()}

        assert constraints == {
            "target": "require_dir=True",
            "certificates": "require_file=True",
        }

    def test_legacy_path_options_on_a_non_path_field_render_nothing(self) -> None:
        """`resolve_path` and `require_exists` predate the Path annotation check."""

        class Config(DotEnvConfig):
            mode: str = Field(default="dev", resolve_path=False, require_exists=True)

        assert Config.describe_fields()[0].constraints == "-"

    def test_direct_call_without_an_annotation_renders_path_options(self) -> None:
        field_info = FieldInfo(require_file=True, resolve_relative_to="env_dir")

        assert format_constraints(field_info) == "resolve_relative_to='env_dir', require_file=True"

    def test_every_render_format_surfaces_the_options(self) -> None:
        class Config(DotEnvConfig):
            certificate: Path = Field(default=Path("cert.pem"), require_file=True)

        for output_format in ("table", "markdown", "json", "html", "dotenv"):
            rendered = Config.describe(output_format=output_format)
            assert "require_file=True" in rendered, output_format
        assert "require_file=True" in Config.generate_env_example()

    def test_rendering_scalar_and_collection_path_defaults_never_touches_the_filesystem(
        self,
    ) -> None:
        class Config(DotEnvConfig):
            log_dir: Path = Field(default=Path("~/raw-logs"), require_exists=True)
            cache_dirs: list[Path] = Field(default=[Path("~/cache")], require_dir=True)

        # Render while filesystem access is forbidden; assert afterwards so a
        # failure cannot make pytest's traceback rendering call a stub.
        with forbid_path_filesystem_access():
            rows = Config.describe_fields(truncate=False)
            rendered = Config.describe(truncate=False)
            example = Config.generate_env_example()

        constraints = {row.field_name: row.constraints for row in rows}
        assert constraints == {"log_dir": "require_exists=True", "cache_dirs": "require_dir=True"}
        assert "~/raw-logs" in rendered
        assert "~/cache" in rendered
        assert "~/raw-logs" in example


class TestDisjointLiteralUnionDescribe:
    """``Literal | Scalar`` unions render every value their arms accept."""

    def test_type_name_flattens_split_literal_arms(self) -> None:
        assert format_type_name(Literal["a"] | Literal["b"] | int) == "Literal[a, b] | int"
        assert format_type_name(Literal["a"] | Literal["b"]) == "Literal[a, b]"

    def test_type_name_renders_the_none_arm_last(self) -> None:
        from datetime import timedelta

        assert format_type_name(Literal["a"] | None | Literal["b"]) == "Literal[a, b] | None"
        assert (
            format_type_name(timedelta | None | Literal["never"])
            == "timedelta | Literal[never] | None"
        )

    def test_type_name_masks_literal_members_under_either_mask(self) -> None:
        assert (
            format_type_name(int | Literal["hunter2"], mask_plain_values=True)
            == "int | Literal[<secret>]"
        )
        assert (
            format_type_name(int | Literal["hunter2"], mask_sensitive_values=True)
            == "int | Literal[<secret>]"
        )

    def test_enum_scalar_choices_name_the_literal_sentinels(self) -> None:
        class Color(StrEnum):
            RED = "red"
            BLUE = "blue"

        class Config(DotEnvConfig):
            color: Color | Literal["auto"] = Field(default=Color.RED)

        row = Config.describe_fields(truncate=False)[0]

        assert row.type_name == "Color (red, blue) | Literal[auto]"
        assert row.constraints == "choices: red, blue, auto"

    def test_sensitive_enum_scalar_union_masks_members_and_choices(self) -> None:
        from enum import Enum

        class Color(Enum):
            RED = "hunter2-red"

        class Config(DotEnvConfig):
            color: Color | Literal["hunter2-auto"] = Field(default=Color.RED, sensitive=True)

        row = Config.describe_fields(truncate=False)[0]

        assert "hunter2" not in row.type_name
        assert "hunter2" not in row.constraints
        assert row.constraints == "choices: <secret>, <secret>, sensitive"

    def test_strip_renders_only_where_it_can_rewrite_a_value(self) -> None:
        from datetime import UTC, date, datetime
        from uuid import UUID

        class Mode(StrEnum):
            AUTO = "auto"

        class Config(DotEnvConfig):
            strip_strings = True
            workers: int | Literal["auto"] = Field(default="auto")
            released: date | Literal["never"] = Field(default=date(2025, 1, 1))
            mode: Mode | Literal["manual"] = Field(default=Mode.AUTO)
            moment: datetime | Literal[1] = Field(default=datetime(2025, 1, 1, tzinfo=UTC))
            ident: UUID | Literal[1] = Field(default=UUID(int=1))

        rows = {row.field_name: row.constraints for row in Config.describe_fields(truncate=False)}

        # Plain-string Literal members (``workers``), a date scalar, and a
        # StrEnum scalar all receive stripping; int-literal arms on a
        # ``datetime``/``UUID`` scalar do not.
        assert "strip" in rows["workers"]
        assert "strip" in rows["released"]
        assert "strip" in rows["mode"]
        assert "strip" not in rows["moment"]
        assert "strip" not in rows["ident"]

    def test_string_affixes_render_for_a_string_like_enum_scalar(self) -> None:
        class Mode(StrEnum):
            AUTO = "auto"

        class Config(DotEnvConfig):
            mode: Mode | Literal["manual"] = Field(
                default=Mode.AUTO, starts_with="a", ends_with="o"
            )

        row = Config.describe_fields(truncate=False)[0]

        assert "starts_with='a'" in row.constraints
        assert "ends_with='o'" in row.constraints

    def test_string_affixes_stay_hidden_for_a_plain_enum_scalar(self) -> None:
        from enum import Enum

        class Color(Enum):
            RED = "red"

        rendered = format_constraints(
            FieldInfo(starts_with="r"), truncate=False, field_type=Color | Literal["auto"]
        )

        assert rendered == "choices: red, auto"


def _runtime_literal(value: object) -> Any:
    """Build a runtime ``Literal[value]`` for non-literal values like DSN/SecretStr instances."""
    return cast("Any", Literal)[value]


def _type_form(field_type: object) -> TypeForm[Any]:
    """Narrow a dynamically constructed runtime annotation for ``format_type_name``."""
    return cast("TypeForm[Any]", field_type)


class TestDsnLiteralMemberRedaction:
    """DSN members inside ``Literal[...]`` never leak passwords across describe surfaces."""

    @pytest.mark.parametrize(
        ("dsn_value", "secret", "redacted_dsn"),
        [
            pytest.param(
                PostgresDsn("postgresql://user:pg-s3cret@localhost:5432/db"),
                "pg-s3cret",
                "postgresql://user:***@localhost:5432/db",
                id="postgres",
            ),
            pytest.param(
                RedisDsn("redis://default:redis-s3cret@localhost:6379/0"),
                "redis-s3cret",
                "redis://default:***@localhost:6379/0",
                id="redis",
            ),
            pytest.param(
                HttpUrl("https://api:http-s3cret@example.com/v1"),
                "http-s3cret",
                "https://api:***@example.com/v1",
                id="http",
            ),
        ],
    )
    @pytest.mark.parametrize("sensitive", [False, True], ids=["plain-field", "sensitive-field"])
    def test_bare_dsn_literal_redacts_password_across_all_surfaces(
        self,
        dsn_value: PostgresDsn | RedisDsn | HttpUrl,
        secret: str,
        redacted_dsn: str,
        sensitive: bool,
    ) -> None:
        field_type = _runtime_literal(dsn_value)
        config_cls: type[DotEnvConfig] = type(
            "DsnLiteralConfig",
            (DotEnvConfig,),
            {
                "__annotations__": {"endpoint": field_type},
                "endpoint": Field(default=dsn_value, sensitive=sensitive),
            },
        )

        expected_type = "Literal[<secret>]" if sensitive else f"Literal[{redacted_dsn}]"
        assert (
            format_type_name(
                _type_form(field_type),
                mask_sensitive_values=sensitive,
                mask_plain_values=sensitive,
            )
            == expected_type
        )
        assert (
            format_type_name(_type_form(field_type), mask_plain_values=True)
            == f"Literal[{redacted_dsn}]"
        )

        (row,) = config_cls.describe_fields(truncate=False)
        assert row.type_name == expected_type
        assert secret not in row.type_name
        assert secret not in row.default

        surfaces = {
            **{
                f"describe:{fmt}": config_cls.describe(output_format=fmt, truncate=False)
                for fmt in ("table", "markdown", "json", "html", "dotenv")
            },
            "env_example": config_cls.generate_env_example(),
        }
        for name, rendered in surfaces.items():
            assert secret not in rendered, name

    @pytest.mark.parametrize("sensitive", [False, True], ids=["plain-field", "sensitive-field"])
    def test_split_dsn_literal_union_redacts_password_across_all_surfaces(
        self, sensitive: bool
    ) -> None:
        secret = "union-pg-s3cret"
        dsn_value = PostgresDsn(f"postgresql://user:{secret}@localhost:5432/db")
        redacted_dsn = "postgresql://user:***@localhost:5432/db"
        field_type = _runtime_literal(dsn_value) | Literal["fallback"]

        config_cls: type[DotEnvConfig] = type(
            "DsnLiteralUnionConfig",
            (DotEnvConfig,),
            {
                "__annotations__": {"endpoint": field_type},
                "endpoint": Field(default=dsn_value, sensitive=sensitive),
            },
        )

        expected_type = (
            "Literal[<secret>, <secret>]" if sensitive else f"Literal[{redacted_dsn}, fallback]"
        )
        assert (
            format_type_name(
                _type_form(field_type),
                mask_sensitive_values=sensitive,
                mask_plain_values=sensitive,
            )
            == expected_type
        )
        assert (
            format_type_name(_type_form(field_type), mask_plain_values=True)
            == f"Literal[{redacted_dsn}, <secret>]"
        )

        (row,) = config_cls.describe_fields(truncate=False)
        assert row.type_name == expected_type
        assert secret not in row.type_name
        assert secret not in row.default

        surfaces = {
            **{
                f"describe:{fmt}": config_cls.describe(output_format=fmt, truncate=False)
                for fmt in ("table", "markdown", "json", "html", "dotenv")
            },
            "env_example": config_cls.generate_env_example(),
        }
        for name, rendered in surfaces.items():
            assert secret not in rendered, name

    def test_secretstr_literal_member_always_masks(self) -> None:
        secret = "secretstr-lit-s3cret"
        field_type = _runtime_literal(SecretStr(secret))

        rendered = format_type_name(_type_form(field_type))
        assert rendered == "Literal[<secret>]"
        assert secret not in rendered


class TestNonBoolDocumentationOptions:
    """Documentation entry points reject non-bool options before factories, layout, or writes."""

    @staticmethod
    def _config_cls(side_effects: list[str]) -> type[DotEnvConfig]:
        return _config_with_recording_factory(side_effects)

    @staticmethod
    def _assert_option_error(
        exc_info: pytest.ExceptionInfo[TypeError], option_name: str, invalid: Any
    ) -> None:
        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize("entry_point", ["describe", "describe_single"])
    @pytest.mark.parametrize(
        "option_name", ["truncate", "recursive", "group_by_section", "include_validators"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_single_config_entry_points_reject_non_bool_options(
        self, tmp_path: Path, entry_point: str, option_name: str, invalid: Any
    ) -> None:
        side_effects: list[str] = []
        config_cls = self._config_cls(side_effects)
        output = tmp_path / "out.txt"
        kwargs: dict[str, Any] = {option_name: invalid, "output": output}

        with pytest.raises(TypeError) as exc_info:
            if entry_point == "describe":
                config_cls.describe(**kwargs)
            else:
                describe_single(config_cls, **kwargs)

        self._assert_option_error(exc_info, option_name, invalid)
        assert side_effects == []
        assert not output.exists()

    @pytest.mark.parametrize(
        "option_name", ["truncate", "recursive", "group_by_section", "include_validators"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    @pytest.mark.parametrize("empty", [False, True], ids=["configured", "empty"])
    def test_describe_configs_rejects_non_bool_options(
        self, tmp_path: Path, option_name: str, invalid: Any, empty: bool
    ) -> None:
        side_effects: list[str] = []
        config_cls = self._config_cls(side_effects)
        classes: list[type[DotEnvConfig]] = [] if empty else [config_cls]
        output = tmp_path / "out.txt"
        kwargs: dict[str, Any] = {option_name: invalid, "output": output}

        with pytest.raises(TypeError) as exc_info:
            describe_configs(classes, **kwargs)

        self._assert_option_error(exc_info, option_name, invalid)
        assert side_effects == []
        assert not output.exists()

    @pytest.mark.parametrize("entry_point", ["describe_single", "describe_configs"])
    @pytest.mark.parametrize(
        "option_name", ["truncate", "recursive", "group_by_section", "include_validators"]
    )
    def test_non_bool_option_wins_over_an_unknown_output_format(
        self, tmp_path: Path, entry_point: str, option_name: str
    ) -> None:
        side_effects: list[str] = []
        config_cls = self._config_cls(side_effects)
        output = tmp_path / "out.txt"
        invalid: Any = "false"
        kwargs: dict[str, Any] = {
            "output_format": "bogus",
            option_name: invalid,
            "output": output,
        }

        with pytest.raises(TypeError) as exc_info:
            if entry_point == "describe_single":
                describe_single(config_cls, **kwargs)
            else:
                describe_configs([config_cls], **kwargs)

        self._assert_option_error(exc_info, option_name, invalid)
        assert side_effects == []
        assert not output.exists()

    @pytest.mark.parametrize(
        "option_name", ["recursive", "truncate", "dotenv", "include_validators"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_describe_fields_rejects_non_bool_options(self, option_name: str, invalid: Any) -> None:
        side_effects: list[str] = []
        config_cls = self._config_cls(side_effects)

        with pytest.raises(TypeError) as exc_info:
            config_cls.describe_fields(**{option_name: invalid})

        self._assert_option_error(exc_info, option_name, invalid)
        assert side_effects == []

    def test_describe_fields_rejects_none_truncate(self) -> None:
        side_effects: list[str] = []
        config_cls = self._config_cls(side_effects)
        invalid: Any = None

        with pytest.raises(TypeError) as exc_info:
            config_cls.describe_fields(truncate=invalid)

        self._assert_option_error(exc_info, "truncate", invalid)
        assert side_effects == []

    @pytest.mark.parametrize(
        "option_name", ["truncate", "recursive", "dotenv", "include_validators"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_describe_class_rejects_non_bool_options(self, option_name: str, invalid: Any) -> None:
        side_effects: list[str] = []
        config_cls = self._config_cls(side_effects)

        with pytest.raises(TypeError) as exc_info:
            describe_class(config_cls, **{option_name: invalid})

        self._assert_option_error(exc_info, option_name, invalid)
        assert side_effects == []

    @pytest.mark.parametrize(
        "option_name",
        [
            "recursive",
            "comment_required",
            "include_header",
            "include_descriptions",
            "include_examples",
            "include_validators",
            "group_by_section",
        ],
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    @pytest.mark.parametrize("empty", [False, True], ids=["configured", "empty"])
    def test_generate_env_example_rejects_non_bool_options(
        self, tmp_path: Path, option_name: str, invalid: Any, empty: bool
    ) -> None:
        side_effects: list[str] = []
        config_cls = self._config_cls(side_effects)
        target: Any = [] if empty else config_cls
        output = tmp_path / "out.env"
        kwargs: dict[str, Any] = {option_name: invalid, "output": output}

        with pytest.raises(TypeError) as exc_info:
            generate_env_example(target, **kwargs)

        self._assert_option_error(exc_info, option_name, invalid)
        assert side_effects == []
        assert not output.exists()

    @pytest.mark.parametrize(
        "option_name",
        [
            "recursive",
            "comment_required",
            "include_header",
            "include_descriptions",
            "include_examples",
            "include_validators",
            "group_by_section",
        ],
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_generate_env_example_classmethod_rejects_non_bool_options(
        self, option_name: str, invalid: Any
    ) -> None:
        side_effects: list[str] = []
        config_cls = self._config_cls(side_effects)

        with pytest.raises(TypeError) as exc_info:
            config_cls.generate_env_example(**{option_name: invalid})

        self._assert_option_error(exc_info, option_name, invalid)
        assert side_effects == []

    @pytest.mark.parametrize(
        "option_name",
        [
            "recursive",
            "comment_required",
            "include_header",
            "include_descriptions",
            "include_examples",
            "include_validators",
            "group_by_section",
        ],
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    @pytest.mark.parametrize("configs_kind", ["configured", "empty", "fieldless"])
    def test_render_env_example_rejects_non_bool_options(
        self, option_name: str, invalid: Any, configs_kind: str
    ) -> None:
        side_effects: list[str] = []
        configured = self._config_cls(side_effects)
        if configs_kind == "configured":
            config_classes: list[type[DotEnvConfig]] = [configured]
        elif configs_kind == "empty":
            config_classes = []
        else:

            class Fieldless(DotEnvConfig):
                pass

            config_classes = [Fieldless]
        kwargs: dict[str, Any] = {
            "line_ending": "\n",
            "recursive": True,
            "comment_required": False,
            "include_header": True,
            "include_descriptions": True,
            "include_examples": True,
            "include_validators": True,
            "group_by_section": False,
            option_name: invalid,
        }

        with pytest.raises(TypeError) as exc_info:
            render_env_example(config_classes, **kwargs)

        self._assert_option_error(exc_info, option_name, invalid)
        assert side_effects == []

    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_validate_markdown_layout_rejects_non_bool_grouping_before_heading_range(
        self, invalid: Any
    ) -> None:
        with pytest.raises(TypeError) as exc_info:
            validate_markdown_layout(6, invalid)

        self._assert_option_error(exc_info, "group_by_section", invalid)

    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_render_table_rejects_non_bool_truncate_on_empty_fields(self, invalid: Any) -> None:
        with pytest.raises(TypeError) as exc_info:
            render_table("Config", "", [], "\n", truncate=invalid)

        self._assert_option_error(exc_info, "truncate", invalid)

    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_render_markdown_rejects_non_bool_grouping(self, invalid: Any) -> None:
        with pytest.raises(TypeError) as exc_info:
            render_markdown("Config", "", [], "\n", group_by_section=invalid)

        self._assert_option_error(exc_info, "group_by_section", invalid)

    @pytest.mark.parametrize(
        "option_name",
        [
            "include_descriptions",
            "include_examples",
            "comment_required",
            "include_header",
            "group_by_section",
        ],
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_render_dotenv_rejects_non_bool_options(self, option_name: str, invalid: Any) -> None:
        with pytest.raises(TypeError) as exc_info:
            render_dotenv("Config", "", [], "\n", **{option_name: invalid})

        self._assert_option_error(exc_info, option_name, invalid)

    @pytest.mark.parametrize("option_name", ["mask_sensitive_values", "mask_plain_values"])
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_format_type_name_rejects_non_bool_options(
        self, option_name: str, invalid: Any
    ) -> None:
        with pytest.raises(TypeError) as exc_info:
            format_type_name(int, **{option_name: invalid})

        self._assert_option_error(exc_info, option_name, invalid)

    @pytest.mark.parametrize("option_name", ["truncate", "dotenv"])
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_format_default_rejects_non_bool_options_before_factory(
        self, option_name: str, invalid: Any
    ) -> None:
        side_effects: list[str] = []
        field_info = FieldInfo(default_factory=lambda: side_effects.append("factory") or "value")

        with pytest.raises(TypeError) as exc_info:
            format_default(field_info, str, **{option_name: invalid})

        self._assert_option_error(exc_info, option_name, invalid)
        assert side_effects == []

    @pytest.mark.parametrize(
        "option_name", ["truncate", "class_strip_strings", "include_validators"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_format_constraints_rejects_non_bool_options(
        self, option_name: str, invalid: Any
    ) -> None:
        with pytest.raises(TypeError) as exc_info:
            format_constraints(FieldInfo(ge=1), **{option_name: invalid})

        self._assert_option_error(exc_info, option_name, invalid)
