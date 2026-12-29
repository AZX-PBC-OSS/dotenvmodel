"""Tests for union type support and limitations.

Covers the legacy multi-member union contract and the disjoint
``Literal | Scalar`` unions that ``dotenvmodel/coercion.py`` resolves through
one shared representation: coercion, ambiguous/overlapping declaration
rejection, typed override adoption, and the shared type predicates.
"""

import types
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum, IntEnum, IntFlag, StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from uuid import UUID

import pytest
from typing_extensions import TypeForm

from dotenvmodel import ConstraintViolationError, DotEnvConfig, Field, MissingFieldError
from dotenvmodel._constants import SENSITIVE_MASK
from dotenvmodel._declared_members import declared_disjoint_union
from dotenvmodel.coercion import (
    coerce_value,
    is_bool_scalar_type,
    is_date_type,
    is_disjoint_union_literal_value,
    is_literal_or_enum_type,
    is_non_finite_capable_type,
    is_non_string_scalar_type,
    is_string_like_type,
    matches_declared_member,
)
from dotenvmodel.exceptions import TypeCoercionError
from dotenvmodel.fields import FieldInfo
from dotenvmodel.types import HttpUrl, Json, PostgresDsn, RedisDsn, SecretStr


def _declaring_config(field_type: Any, field_info: FieldInfo) -> type[DotEnvConfig]:
    """Declare one field with *field_type* on a fresh config class."""
    return type(
        "Config",
        (DotEnvConfig,),
        {"__annotations__": {"value": field_type}, "value": field_info},
    )


def _type_form(field_type: object) -> TypeForm[Any]:
    """Assert a runtime annotation pyright's provisional ``TypeForm`` support rejects.

    pyright reports a non-string ``Literal[...]`` expression as its members'
    ``UnionType``; at runtime it is a valid annotation, which is exactly what
    these tests exercise.
    """
    return cast("TypeForm[Any]", field_type)


def _module_from_source(name: str, source: str) -> types.ModuleType:
    """Execute *source* as a fresh module, exactly as an import would.

    A PEP 695 alias evaluates its body on first access, so a module that
    declares an alias before the names its body references is only able to
    resolve it once the module has finished executing — the lazy-alias seam
    the field pipeline's declaration check exists for.
    """
    module = types.ModuleType(name)
    exec(source, module.__dict__)
    return module


class _Mode(StrEnum):
    RED = "red"
    BLUE = "blue"


class _Shade(Enum):
    SCARLET = "red"


class _Priority(IntEnum):
    LOW = 1
    HIGH = 2


class _Permission(IntFlag):
    READ = 1
    WRITE = 2


_NEVER_UUID = UUID("12345678-1234-5678-1234-567812345678")

type _WorkerCount = int | Literal["auto"]
type _OverlappingWorkerCount = int | Literal["1"]


class TestUnionTypes:
    """Test Union type support."""

    def test_optional_union_with_value(self) -> None:
        """Test Optional union (T | None) with value."""

        class Config(DotEnvConfig):
            value: str | None = Field()

        config = Config.load_from_dict({"VALUE": "hello"})
        assert config.value == "hello"

    def test_optional_union_with_none(self) -> None:
        """Test Optional union (T | None) with None."""

        class Config(DotEnvConfig):
            value: str | None = Field()

        config = Config.load_from_dict({})
        assert config.value is None

    def test_optional_union_with_empty_string(self) -> None:
        """Test Optional union (T | None) with empty string."""

        class Config(DotEnvConfig):
            value: str | None = Field()

        config = Config.load_from_dict({"VALUE": ""})
        assert config.value is None

    def test_optional_int_union(self) -> None:
        """Test Optional[int] union."""

        class Config(DotEnvConfig):
            port: int | None = Field()

        config = Config.load_from_dict({"PORT": "8000"})
        assert config.port == 8000

        config2 = Config.load_from_dict({})
        assert config2.port is None

    def test_non_optional_union_not_supported(self) -> None:
        """Test that non-optional Union types are not supported."""

        class Config(DotEnvConfig):
            value: str | int = Field()

        # Non-optional unions raise TypeCoercionError with clear message
        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"VALUE": "hello"})

        # Check for error message about Union types not being supported
        error_msg = str(exc_info.value)
        assert "Union types with multiple non-None types are not supported" in error_msg
        assert "Use Optional[T] or T | None" in error_msg

    def test_multiple_optional_fields(self) -> None:
        """Test multiple Optional fields in same config."""

        class Config(DotEnvConfig):
            name: str | None = Field()
            age: int | None = Field()
            active: bool | None = Field()

        config = Config.load_from_dict(
            {
                "NAME": "Alice",
                "AGE": "30",
            }
        )

        assert config.name == "Alice"
        assert config.age == 30
        assert config.active is None


class TestDisjointLiteralUnionDeclaration:
    """A Literal-bearing union is rejected once, at class definition."""

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(int | Literal["1"], id="wire-overlap"),
            pytest.param(bool | Literal["yes"], id="bool-wire-overlap"),
            pytest.param(int | Literal[1], id="runtime-overlap"),
            pytest.param(str | Literal["a"], id="str-scalar"),
            pytest.param(Path | Literal["a"], id="path-scalar"),
            pytest.param(SecretStr | Literal["a"], id="secret-scalar"),
            pytest.param(HttpUrl | Literal["a"], id="dsn-scalar"),
            pytest.param(list[int] | Literal["a"], id="list-scalar"),
            pytest.param(int | float | Literal["a"], id="two-scalars"),
            pytest.param(int | Literal[None], id="none-inside-literal"),
            pytest.param(int | Literal["1"] | None, id="optional-overlap"),
        ],
    )
    def test_a_union_the_loader_cannot_honour_fails_class_definition(self, field_type: Any) -> None:
        with pytest.raises(TypeError, match="Literal union that is not loadable"):
            _declaring_config(field_type, Field())

    def test_a_resolvable_alias_is_validated_like_the_annotation_it_stands_for(self) -> None:
        with pytest.raises(TypeError, match="not loadable"):
            _declaring_config(_OverlappingWorkerCount, Field())

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(list[int | Literal["1"]], id="list-element"),
            pytest.param(dict[str, int | Literal["1"]], id="dict-value"),
            pytest.param(list[int | Literal["1"]] | None, id="optional-list-element"),
        ],
    )
    def test_a_union_nested_in_a_collection_is_also_rejected(self, field_type: Any) -> None:
        with pytest.raises(TypeError, match="not loadable"):
            _declaring_config(field_type, Field())

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(Json[int | Literal["1"]], id="json-payload"),
            pytest.param(Callable[[int | Literal["1"]], None], id="callable-signature"),
        ],
    )
    def test_opaque_payloads_keep_their_own_union_handling(self, field_type: Any) -> None:
        """A Json payload or callable signature is not an external string field."""

        assert _declaring_config(field_type, Field()).get_fields()["value"][0] == field_type

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(str | int, id="str-or-int"),
            pytest.param(int | float, id="int-or-float"),
            pytest.param(PostgresDsn | RedisDsn | None, id="multi-dsn"),
        ],
    )
    def test_legacy_unions_without_a_literal_arm_stay_tolerated(self, field_type: Any) -> None:
        """A union with no Literal arm keeps its existing load-time rejection."""

        config_cls = _declaring_config(field_type, Field(default=None))
        assert config_cls.get_fields()["value"][0] == field_type
        with pytest.raises(
            TypeCoercionError,
            match="Union types with multiple non-None types are not supported",
        ):
            config_cls.load_from_dict({"VALUE": "1"})

    def test_numeric_enum_value_with_custom_display_rejects_shared_integer_spelling(self) -> None:
        class DisplayInt(int):
            def __str__(self) -> str:
                return "one"

        class Version(Enum):
            CURRENT = DisplayInt(1)

        with pytest.raises(TypeError, match="cannot be loaded unambiguously"):
            _declaring_config(int | Literal[Version.CURRENT], Field())

    def test_a_sensitive_declaration_never_renders_its_member_values(self) -> None:
        with pytest.raises(TypeError) as exc_info:
            _declaring_config(int | Literal[123456], Field(sensitive=True))

        assert "123456" not in str(exc_info.value)
        assert "<literal>" in str(exc_info.value)

    def test_a_type_derived_sensitive_declaration_never_renders_member_values(self) -> None:
        class Credential(Enum):
            TOKEN = SecretStr("hunter2")

        with pytest.raises(TypeError) as exc_info:
            _declaring_config(int | Literal[Credential.TOKEN], Field())

        assert "hunter2" not in str(exc_info.value)

    def test_an_unresolvable_alias_defers_its_failure_to_load(self) -> None:
        """There is no live type to analyse, so load owns the alias failure."""
        alias_namespace: dict[str, Any] = {}
        exec("type Loop = Loop\n", alias_namespace)  # the cycle needs lazy alias source

        config_cls = _declaring_config(alias_namespace["Loop"], Field())

        with pytest.raises(TypeCoercionError, match="cyclic type alias"):
            config_cls.load_from_dict({})

    def test_a_forward_reference_union_is_checked_after_resolution(self) -> None:
        with pytest.raises(TypeError, match="not loadable"):

            class Config(DotEnvConfig):
                value: "int | Literal[123456]" = Field()

    def test_an_unresolved_sensitive_union_does_not_render_literal_members(self) -> None:
        with pytest.raises(TypeError) as exc_info:
            _declaring_config("MissingScalar | Literal['hunter2-secret']", Field(sensitive=True))

        message = str(exc_info.value)
        assert "<sensitive>" in message
        assert "hunter2-secret" not in message
        assert isinstance(exc_info.value.__cause__, NameError)
        assert "MissingScalar" in str(exc_info.value.__cause__)


class TestDisjointLiteralUnionCoercion:
    """Every supported scalar family coexists with Literal sentinels."""

    @pytest.mark.parametrize(
        ("field_type", "external", "expected"),
        [
            pytest.param(int | Literal["auto"], "auto", "auto", id="int-literal"),
            pytest.param(int | Literal["auto"], "42", 42, id="int-scalar"),
            pytest.param(float | Literal["off"], "off", "off", id="float-literal"),
            pytest.param(float | Literal["off"], "1.5", 1.5, id="float-scalar"),
            pytest.param(Decimal | Literal["off"], "off", "off", id="decimal-literal"),
            pytest.param(Decimal | Literal["off"], "1.5", Decimal("1.5"), id="decimal-scalar"),
            pytest.param(bool | Literal["auto"], "auto", "auto", id="bool-literal"),
            pytest.param(bool | Literal["auto"], "yes", True, id="bool-scalar"),
            pytest.param(date | Literal["never"], "never", "never", id="date-literal"),
            pytest.param(
                date | Literal["never"],
                "2025-01-15",
                date(2025, 1, 15),
                id="date-scalar",
            ),
            pytest.param(datetime | Literal["never"], "never", "never", id="datetime-literal"),
            pytest.param(
                datetime | Literal["never"],
                "2025-01-15T10:30:00",
                datetime.fromisoformat("2025-01-15T10:30:00"),
                id="datetime-scalar",
            ),
            pytest.param(timedelta | Literal["never"], "never", "never", id="timedelta-literal"),
            pytest.param(
                timedelta | Literal["never"],
                "10s",
                timedelta(seconds=10),
                id="timedelta-scalar",
            ),
            pytest.param(UUID | Literal["auto"], "auto", "auto", id="uuid-literal"),
            pytest.param(
                UUID | Literal["auto"],
                str(_NEVER_UUID),
                _NEVER_UUID,
                id="uuid-scalar",
            ),
            pytest.param(_Mode | Literal["auto"], "auto", "auto", id="strenum-literal"),
            pytest.param(_Mode | Literal["auto"], "red", _Mode.RED, id="strenum-scalar"),
            pytest.param(_Shade | Literal["auto"], "auto", "auto", id="enum-literal"),
            pytest.param(_Shade | Literal["auto"], "red", _Shade.SCARLET, id="enum-scalar"),
            pytest.param(
                _Permission | Literal["all"],
                "3",
                _Permission.READ | _Permission.WRITE,
                id="intflag-combined-scalar",
            ),
        ],
    )
    def test_each_family_coerces_sentinels_and_scalar_values(
        self, field_type: object, external: str, expected: object
    ) -> None:
        result = coerce_value("field", external, _type_form(field_type), "FIELD")

        assert result == expected
        assert type(result) is type(expected)

    def test_arm_order_does_not_change_matching(self) -> None:
        """The same union declared literal-first behaves identically."""
        for field_type in (int | Literal["auto"], Literal["auto"] | int):
            assert coerce_value("field", "auto", _type_form(field_type), "FIELD") == "auto"
            assert coerce_value("field", "42", _type_form(field_type), "FIELD") == 42

    def test_split_literal_arms_are_flattened_in_declaration_order(self) -> None:
        """``Literal["a"] | Literal["b"]`` matches like one combined Literal arm."""
        field_type = Literal["a"] | Literal["b"] | int

        assert coerce_value("field", "a", _type_form(field_type), "FIELD") == "a"
        assert coerce_value("field", "b", _type_form(field_type), "FIELD") == "b"
        assert coerce_value("field", "3", _type_form(field_type), "FIELD") == 3

    def test_flattened_literal_union_rejects_none_when_required(self) -> None:
        """A required flattened literal union has no external None spelling."""
        field_type = Literal["a"] | Literal["b"]

        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("field", None, _type_form(field_type), "FIELD")

        error = exc_info.value
        assert error.field_name == "field"
        assert error.env_var_name == "FIELD"
        assert error.error_msg == "Value cannot be None for Literal type"
        assert error.value is None

    def test_flattened_literal_union_accepts_none_when_optional(self) -> None:
        """An optional flattened literal union keeps the ordinary optional codec."""
        field_type = Literal["a"] | Literal["b"] | None

        assert coerce_value("field", None, _type_form(field_type), "FIELD") is None

    def test_sensitive_flattened_literal_union_none_rejects_with_detached_chain(self) -> None:
        """Sensitive flattened literal unions reject None without ambient cause/context."""
        field_type = Literal["a"] | Literal["b"]

        with pytest.raises(TypeCoercionError) as exc_info:
            try:
                raise RuntimeError("ambient-secret")
            except RuntimeError:
                coerce_value("field", None, _type_form(field_type), "FIELD", Field(sensitive=True))

        error = exc_info.value
        assert error.error_msg == "Value cannot be None for Literal type"
        assert error.value is None
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_reordered_literal_unions_preserve_their_distinct_declaration_orders(self) -> None:
        """Memoised analysis keeps equal-but-reordered unions in separate cache slots."""
        # ``int | Literal["alpha-order", "beta-order"]`` and
        # ``Literal["beta-order", "alpha-order"] | int`` are distinct runtime
        # union objects that may compare equal with identical hashes;
        # memoisation must still preserve each order.
        first = int | Literal["alpha-order", "beta-order"]
        second = Literal["beta-order", "alpha-order"] | int
        split_first = Literal["split-alpha"] | int | Literal["split-beta"]
        split_second = Literal["split-beta"] | Literal["split-alpha"] | int

        ab = declared_disjoint_union(_type_form(first))
        ba = declared_disjoint_union(_type_form(second))
        split_ab = declared_disjoint_union(_type_form(split_first))
        split_ba = declared_disjoint_union(_type_form(split_second))

        assert ab is not None and ab.literal_values == ("alpha-order", "beta-order")
        assert ba is not None and ba.literal_values == ("beta-order", "alpha-order")
        assert split_ab is not None and split_ab.literal_values == ("split-alpha", "split-beta")
        assert split_ba is not None and split_ba.literal_values == ("split-beta", "split-alpha")

    def test_optional_blank_value_is_none_before_literal_matching(self) -> None:
        """An optional union's blank value is ``None`` even with a declared ``""``."""
        field_type = int | Literal[""] | None

        assert coerce_value("field", "", _type_form(field_type), "FIELD") is None
        assert coerce_value("field", None, _type_form(field_type), "FIELD") is None

    def test_required_blank_value_matches_a_declared_empty_member(self) -> None:
        """A required ``int | Literal[""]`` keeps ``""`` rather than treating it as unset."""
        field_type = int | Literal[""]

        result = coerce_value("field", "", _type_form(field_type), "FIELD")

        assert result == ""
        assert type(result) is str

    def test_required_blank_value_for_a_bool_arm_coerces_to_false(self) -> None:
        """A non-optional blank delegates to the plain ``bool`` contract."""
        assert coerce_value("field", "", _type_form(bool | Literal["auto"]), "FIELD") is False

    def test_literal_match_wins_before_scalar_parsing(self) -> None:
        """A sentinel returns as declared, never as the scalar's parsed value."""
        result = coerce_value("field", "never", _type_form(timedelta | Literal["never"]), "FIELD")

        assert result == "never"
        assert type(result) is str

    def test_ambiguous_literal_matches_never_fall_through_to_the_scalar_arm(self) -> None:
        """Two distinct literal types matching one input fails closed."""
        field_type = UUID | Literal[1, True]

        with pytest.raises(TypeCoercionError, match="Ambiguous value") as exc_info:
            coerce_value("field", "1", _type_form(field_type), "FIELD")

        assert "members of type bool, int" in str(exc_info.value)

    def test_alias_expands_to_the_same_union_contract(self) -> None:
        """A PEP 695 alias behaves exactly like the annotation it stands for."""
        assert coerce_value("field", "auto", _WorkerCount, "FIELD") == "auto"
        assert coerce_value("field", "8", _WorkerCount, "FIELD") == 8

    def test_collection_elements_use_the_union_contract(self) -> None:
        """A disjoint union inside ``list``/``dict`` coerces element by element."""
        list_type = list[int | Literal["auto"]]
        dict_type = dict[str, timedelta | Literal["never"]]

        assert coerce_value("field", "1,auto,3", list_type, "FIELD") == [1, "auto", 3]
        assert coerce_value("field", "a=never,b=10s", dict_type, "FIELD") == {
            "a": "never",
            "b": timedelta(seconds=10),
        }

    def test_case_insensitive_matching_returns_the_declared_spelling(self) -> None:
        """``case_sensitive=False`` folds only the plain-string sentinel."""
        field_type = int | Literal["AUTO"]

        result = coerce_value(
            "field", "auto", _type_form(field_type), "FIELD", Field(case_sensitive=False)
        )

        assert result == "AUTO"
        assert type(result) is str

    def test_enum_literal_member_returns_the_member(self) -> None:
        """A non-string Literal member is matched through its own spelling rules."""
        result = coerce_value("field", "red", _type_form(timedelta | Literal[_Mode.RED]), "FIELD")

        assert result is _Mode.RED

    def test_bytes_member_matches_its_utf8_spelling(self) -> None:
        """A ``bytes`` sentinel matches the UTF-8 encoding of the external value."""
        result = coerce_value("field", "auto", _type_form(UUID | Literal[b"auto"]), "FIELD")

        assert result == b"auto"
        assert type(result) is bytes

    def test_bytes_member_without_a_utf8_spelling_keeps_the_union_valid(self) -> None:
        """A non-UTF-8 ``bytes`` sentinel simply has no external spelling to collide with."""
        field_type = UUID | Literal[b"\xff"]

        assert coerce_value("field", str(_NEVER_UUID), _type_form(field_type), "FIELD") == (
            _NEVER_UUID
        )

    def test_duplicate_members_across_split_arms_are_deduplicated(self) -> None:
        """A member repeated across split Literal arms cannot manufacture an ambiguity."""
        field_type = Literal["a", 1] | Literal[1] | None

        result = coerce_value("field", "1", _type_form(field_type), "FIELD")

        assert result == 1
        assert type(result) is int


class TestDisjointLiteralUnionRejection:
    """Unsupported or ambiguous-by-construction declarations fail at coercion."""

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(str | Literal["a"], id="str-scalar"),
            pytest.param(Path | Literal["a"], id="path-scalar"),
            pytest.param(SecretStr | Literal["a"], id="secret-scalar"),
            pytest.param(HttpUrl | Literal["a"], id="dsn-scalar"),
            pytest.param(list[int] | Literal["a"], id="list-scalar"),
            pytest.param(dict[str, int] | Literal["a"], id="dict-scalar"),
            pytest.param(Json[int] | Literal["a"], id="json-scalar"),
            pytest.param(Any | Literal["a"], id="any-scalar"),
            pytest.param(object | Literal["a"], id="object-scalar"),
            pytest.param(Annotated[int, "note"] | Literal["a"], id="annotated-scalar"),
            pytest.param(int | float | Literal["a"], id="two-scalars"),
            pytest.param(Enum | Literal["a"], id="bare-enum"),
            pytest.param(
                int | Literal[3.14],  # ty: ignore[invalid-type-form]  # Runtime Literal accepts a float member; the checker enforces typing's documented member types.
                id="float-literal-member",
            ),
            pytest.param(int | Literal[None], id="none-inside-literal"),
        ],
    )
    def test_unsupported_declarations_are_rejected(self, field_type: object) -> None:
        with pytest.raises(TypeCoercionError, match="disjoint Literal union"):
            coerce_value("field", "a", _type_form(field_type), "FIELD")

    def test_unhashable_literal_member_is_rejected_as_a_coercion_error(self) -> None:
        field_type = _type_form(
            int | Literal[[1]]  # ty: ignore[invalid-type-form]  # Runtime rejection is the contract under test.
        )

        with pytest.raises(TypeCoercionError, match="disjoint Literal union"):
            coerce_value("field", "1", field_type, "FIELD")

    def test_unhashable_bare_literal_member_still_coerces_without_hashing_error(self) -> None:
        field_type = _type_form(
            Literal[[1]]  # ty: ignore[invalid-type-form]  # Runtime rejection is the contract under test.
        )

        with pytest.raises(TypeCoercionError, match="Value must be one of"):
            coerce_value("field", "1", field_type, "FIELD")

    def test_nested_config_section_is_not_a_scalar_arm(self) -> None:
        class Section(DotEnvConfig):
            value: str = Field(default="x")

        field_type = Section | Literal["a"]

        with pytest.raises(TypeCoercionError, match="disjoint Literal union"):
            coerce_value("field", "a", _type_form(field_type), "FIELD")

    def test_invalid_union_nested_in_a_collection_is_rejected(self) -> None:
        with pytest.raises(TypeCoercionError, match="cannot be loaded unambiguously"):
            coerce_value("field", "1", _type_form(list[int | Literal["1"]]), "FIELD")

    def test_empty_collection_does_not_hide_an_invalid_element_union(self) -> None:
        field_type = _type_form(list[int | Literal["1"]])

        with pytest.raises(TypeCoercionError, match="cannot be loaded unambiguously"):
            coerce_value("field", "", field_type, "FIELD")

    def test_optional_collection_none_does_not_hide_an_invalid_element_union(self) -> None:
        field_type = _type_form(list[int | Literal["1"]] | None)

        with pytest.raises(TypeCoercionError, match="cannot be loaded unambiguously"):
            coerce_value("field", None, field_type, "FIELD")

    def test_json_payload_union_is_left_to_json_coercion(self) -> None:
        field_type = _type_form(Json[int | Literal["1"]])

        assert coerce_value("field", "1", field_type, "FIELD") == 1

    def test_callable_signature_union_does_not_change_the_unsupported_type_error(self) -> None:
        field_type = _type_form(Callable[[int | Literal["1"]], None])

        with pytest.raises(TypeCoercionError, match="Unsupported generic type"):
            coerce_value("field", "value", field_type, "FIELD")

    def test_numeric_enum_member_rejects_an_integer_spelling_shared_with_the_scalar(self) -> None:
        class Version(Enum):
            CURRENT = 1.0

        with pytest.raises(TypeCoercionError, match="cannot be loaded unambiguously"):
            coerce_value("field", "1", _type_form(int | Literal[Version.CURRENT]), "FIELD")

    def test_enum_string_value_rejects_a_noncanonical_integer_literal_spelling(self) -> None:
        class Code(Enum):
            PADDED = "01"

        with pytest.raises(TypeCoercionError, match="cannot be loaded unambiguously"):
            coerce_value("field", "01", _type_form(Code | Literal[1]), "FIELD")

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(int | Literal[1], id="int-int-member"),
            pytest.param(int | Literal[True], id="int-bool-member"),
            pytest.param(float | Literal[1], id="float-int-member"),
            pytest.param(Decimal | Literal[True], id="decimal-bool-member"),
            pytest.param(bool | Literal[0], id="bool-int-member"),
            pytest.param(_Shade | Literal[_Shade.SCARLET], id="enum-own-member"),
            pytest.param(int | Literal[_Priority.LOW], id="int-intenum-member"),
        ],
    )
    def test_runtime_value_overlaps_are_rejected(self, field_type: object) -> None:
        with pytest.raises(TypeCoercionError, match="cannot be loaded unambiguously"):
            coerce_value("field", "1", _type_form(field_type), "FIELD")

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(int | Literal["123"], id="int-spelling"),
            pytest.param(bool | Literal["yes"], id="bool-spelling"),
            pytest.param(float | Literal["nan"], id="float-nan"),
            pytest.param(Decimal | Literal["1.5"], id="decimal-spelling"),
            pytest.param(date | Literal["2025-01-01"], id="date-spelling"),
            pytest.param(datetime | Literal["2025-01-01T00:00:00"], id="datetime-spelling"),
            pytest.param(timedelta | Literal["10s"], id="timedelta-spelling"),
            pytest.param(
                UUID | Literal["12345678-1234-5678-1234-567812345678"], id="uuid-spelling"
            ),
            pytest.param(_Shade | Literal["red"], id="enum-value"),
        ],
    )
    def test_wire_spelling_overlaps_are_rejected(self, field_type: object) -> None:
        with pytest.raises(TypeCoercionError, match="cannot be loaded unambiguously"):
            coerce_value("field", "1", _type_form(field_type), "FIELD")

    def test_case_insensitive_enum_casefold_collision_is_rejected(self) -> None:
        """A sentinel that only collides under casefolding still overlaps."""
        with pytest.raises(TypeCoercionError, match="cannot be loaded unambiguously"):
            coerce_value(
                "field",
                "RED",
                _type_form(_Shade | Literal["RED"]),
                "FIELD",
                Field(case_sensitive=False),
            )

    def test_case_insensitive_literal_members_must_not_collide(self) -> None:
        """Two sentinels that casefold alike cannot be told apart."""
        with pytest.raises(TypeCoercionError, match="indistinguishable"):
            coerce_value(
                "field",
                "AUTO",
                _type_form(int | Literal["Auto", "auto"]),
                "FIELD",
                Field(case_sensitive=False),
            )

    def test_same_members_remain_distinct_when_matching_is_case_sensitive(self) -> None:
        """The collision is about casefolding, not the declaration itself."""
        result = coerce_value("field", "auto", _type_form(int | Literal["Auto", "auto"]), "FIELD")

        assert result == "auto"

    def test_sensitive_invalid_union_masks_values_and_detaches_the_chain(self) -> None:
        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value(
                "field",
                "10s",
                _type_form(timedelta | Literal["10s"]),
                "FIELD",
                Field(sensitive=True),
            )

        error = exc_info.value
        assert isinstance(error.value, SecretStr)
        assert error.value.get_secret_value() == SENSITIVE_MASK
        assert "10s" not in str(error)
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_sensitive_rejection_does_not_render_a_json_payload_literal(self) -> None:
        field_type = _type_form(Json[Literal["hunter2-secret"]] | Literal["auto"])

        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("field", "auto", field_type, "FIELD", Field(sensitive=True))

        error = exc_info.value
        assert "hunter2-secret" not in str(error)
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_sensitive_flattened_literal_union_masks_members_and_input(self) -> None:
        field_type = _type_form(Literal["hunter2"] | Literal["token-value"])

        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("field", "wrong-value", field_type, "FIELD", Field(sensitive=True))

        error = exc_info.value
        assert isinstance(error.value, SecretStr)
        assert error.value.get_secret_value() == SENSITIVE_MASK
        assert "hunter2" not in str(error)
        assert "token-value" not in str(error)
        assert "wrong-value" not in str(error)
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_sensitive_ambiguous_union_detaches_ambient_context(self) -> None:
        field_type = _type_form(UUID | Literal[1, True])

        with pytest.raises(TypeCoercionError) as exc_info:
            try:
                raise RuntimeError("hunter2-ambient")
            except RuntimeError:
                coerce_value("field", "1", field_type, "FIELD", Field(sensitive=True))

        error = exc_info.value
        assert isinstance(error.value, SecretStr)
        assert error.value.get_secret_value() == SENSITIVE_MASK
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_sensitive_tuple_blank_error_masks_literal_members(self) -> None:
        field_type = _type_form(tuple[int | Literal["auto"], int])

        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("field", ",", field_type, "FIELD", Field(sensitive=True))

        assert "auto" not in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_sensitive_scalar_fallback_error_is_masked_and_detached(self) -> None:
        """A failed scalar-arm delegation never leaks the input or the arm's cause."""
        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value(
                "field",
                "hunter2",
                _type_form(int | Literal["auto"]),
                "FIELD",
                Field(sensitive=True),
            )

        error = exc_info.value
        assert isinstance(error.value, SecretStr)
        assert error.value.get_secret_value() == SENSITIVE_MASK
        assert "hunter2" not in str(error)
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_sensitive_enum_scalar_is_rejected_without_leaking_member_values(self) -> None:
        class Credential(Enum):
            TOKEN = SecretStr("hunter2")

        with pytest.raises(TypeCoercionError, match="sensitive Enum") as exc_info:
            coerce_value("field", "auto", _type_form(Credential | Literal["auto"]), "FIELD")

        assert "hunter2" not in str(exc_info.value)

    def test_sensitive_literal_member_is_rejected_without_leaking_values(self) -> None:
        class Credential(Enum):
            TOKEN = SecretStr("hunter2")

        with pytest.raises(TypeCoercionError, match="sensitive Enum") as exc_info:
            coerce_value("field", "auto", _type_form(int | Literal[Credential.TOKEN]), "FIELD")

        assert "hunter2" not in str(exc_info.value)


class TestDisjointLiteralUnionOverrideAdoption:
    """Typed overrides adopt the literal members first, then the scalar arm."""

    def test_scalar_value_is_adopted_for_the_scalar_arm(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default="auto")

        config = Config.load_from_dict({})

        assert config.with_overrides(worker=7).worker == 7
        assert config.with_overrides(worker="auto").worker == "auto"

    def test_bool_never_satisfies_a_numeric_arm(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default="auto")

        config = Config.load_from_dict({})

        with pytest.raises(TypeCoercionError, match="bool is not a valid override"):
            config.with_overrides(worker=True)

    def test_scalar_override_error_names_the_full_union(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default="auto")

        config = Config.load_from_dict({})

        with pytest.raises(TypeCoercionError) as exc_info:
            config.with_overrides(worker=True)

        assert "declared int | Literal" in str(exc_info.value)

    def test_float_arm_widens_an_int_override(self) -> None:
        class Config(DotEnvConfig):
            ratio: float | Literal["off"] = Field(default=1.0)

        config = Config.load_from_dict({})

        result = config.with_overrides(ratio=5).ratio

        assert result == 5.0
        assert type(result) is float

    def test_date_arm_rejects_a_datetime_override(self) -> None:
        class Config(DotEnvConfig):
            when: date | Literal["never"] = Field(default="never")

        config = Config.load_from_dict({})

        assert config.with_overrides(when=date(2025, 1, 15)).when == date(2025, 1, 15)
        with pytest.raises(TypeCoercionError):
            config.with_overrides(when=datetime.fromisoformat("2025-01-15T10:30:00"))

    def test_enum_member_override_matches_by_exact_type(self) -> None:
        class Config(DotEnvConfig):
            interval: timedelta | Literal[_Mode.RED] | None = Field(default=None)

        config = Config.load_from_dict({})

        assert config.with_overrides(interval=_Mode.RED).interval is _Mode.RED
        assert config.with_overrides(interval=timedelta(seconds=5)).interval == timedelta(seconds=5)
        assert config.with_overrides(interval=None).interval is None
        with pytest.raises(TypeCoercionError):
            config.with_overrides(interval=5)

    def test_optional_union_accepts_none(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] | None = Field(default="auto")

        config = Config.load_from_dict({})

        assert config.with_overrides(worker=None).worker is None

    def test_non_optional_union_rejects_none(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default="auto")

        config = Config.load_from_dict({})

        with pytest.raises(TypeCoercionError, match="Optional"):
            config.with_overrides(worker=None)

    def test_collection_override_adopts_union_elements(self) -> None:
        class Config(DotEnvConfig):
            items: list[int | Literal["auto"]] = Field(default_factory=list)

        config = Config.load_from_dict({})

        assert config.with_overrides(items=["auto", 2]).items == ["auto", 2]
        with pytest.raises(TypeCoercionError):
            config.with_overrides(items=[True])

    def test_pure_literal_union_override_matches_members_by_exact_type(self) -> None:
        class Config(DotEnvConfig):
            level: Literal[1] | Literal[2] = Field(default=1)

        config = Config.load_from_dict({})

        assert config.with_overrides(level=2).level == 2
        with pytest.raises(TypeCoercionError, match="must be one of"):
            config.with_overrides(level=3)

    def test_sensitive_collection_override_error_masks_nested_literal_members(self) -> None:
        class Config(DotEnvConfig):
            items: list[int | Literal["auto"]] = Field(default_factory=list, sensitive=True)

        config = Config.load_from_dict({})

        with pytest.raises(TypeCoercionError) as exc_info:
            config.with_overrides(items=())

        assert "auto" not in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @pytest.mark.parametrize("value", [True, 1.5], ids=["bool", "float"])
    def test_sensitive_union_override_error_is_masked(self, value: object) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default="auto", sensitive=True)

        config = Config.load_from_dict({})

        with pytest.raises(TypeCoercionError) as exc_info:
            config.with_overrides(worker=value)

        error = exc_info.value
        assert error.value == SENSITIVE_MASK
        assert repr(value) not in str(error)
        assert "auto" not in str(error)
        assert error.__cause__ is None
        assert error.__context__ is None


class TestDisjointLiteralUnionPredicates:
    """The shared type predicates report one contract for unions."""

    @pytest.mark.parametrize(
        ("field_type", "expected"),
        [
            pytest.param(int | Literal["auto"], (False, True, False, False, False), id="int"),
            pytest.param(float | Literal["off"], (False, True, False, True, False), id="float"),
            pytest.param(Decimal | Literal["off"], (False, True, False, True, False), id="decimal"),
            pytest.param(bool | Literal["auto"], (False, True, False, False, False), id="bool"),
            pytest.param(date | Literal["never"], (False, True, True, False, False), id="date"),
            pytest.param(
                datetime | Literal["never"],
                (False, True, False, False, False),
                id="datetime",
            ),
            pytest.param(
                timedelta | Literal["never"],
                (False, True, False, False, False),
                id="timedelta",
            ),
            pytest.param(UUID | Literal["auto"], (False, True, False, False, False), id="uuid"),
            pytest.param(_Mode | Literal["auto"], (False, False, False, False, True), id="strenum"),
            pytest.param(_Shade | Literal["auto"], (False, False, False, False, True), id="enum"),
        ],
    )
    def test_predicates_report_the_scalar_arm_family(
        self, field_type: object, expected: tuple[bool, bool, bool, bool, bool]
    ) -> None:
        annotated = _type_form(field_type)

        assert is_string_like_type(annotated) is expected[0]
        assert is_non_string_scalar_type(annotated) is expected[1]
        assert is_date_type(annotated) is expected[2]
        assert is_non_finite_capable_type(annotated) is expected[3]
        assert is_literal_or_enum_type(annotated) is expected[4]

    def test_flattened_multi_literal_union_is_string_like_and_member_aware(self) -> None:
        field_type = _type_form(Literal["a"] | Literal["b"] | None)

        assert is_string_like_type(field_type) is True
        assert is_non_string_scalar_type(field_type) is False
        assert is_date_type(field_type) is False
        assert is_non_finite_capable_type(field_type) is False
        assert is_literal_or_enum_type(field_type) is True
        assert matches_declared_member(field_type, "b") is True
        assert matches_declared_member(field_type, "c") is False

    @pytest.mark.parametrize(
        ("field_type", "value", "expected"),
        [
            pytest.param(int | Literal["auto"], "auto", True, id="literal-member"),
            pytest.param(int | Literal["auto"], "42", False, id="scalar-spelling"),
            pytest.param(int | Literal["auto"], "AUTO", False, id="case-differs"),
            pytest.param(int | Literal["   "], "   ", True, id="whitespace-member"),
            pytest.param(bool | Literal[""], "", True, id="empty-member"),
            pytest.param(_Shade | Literal["auto"], "red", True, id="enum-value"),
            pytest.param(_Shade | Literal["auto"], "SCARLET", True, id="enum-name"),
            pytest.param(_Mode | Literal["auto"], "red", True, id="enum-literal-value"),
        ],
    )
    def test_matches_declared_member_covers_literals_and_enum_arms(
        self, field_type: object, value: str, expected: bool
    ) -> None:
        assert matches_declared_member(_type_form(field_type), value) is expected

    def test_is_disjoint_union_literal_value_keeps_exact_runtime_types(self) -> None:
        field_type = _type_form(UUID | Literal[1])

        assert is_disjoint_union_literal_value(1, field_type) is True
        assert is_disjoint_union_literal_value(True, field_type) is False
        assert is_disjoint_union_literal_value(_NEVER_UUID, field_type) is False

    @pytest.mark.parametrize(
        ("field_type", "expected"),
        [
            pytest.param(bool, True, id="bool"),
            pytest.param(bool | None, True, id="optional-bool"),
            pytest.param(bool | Literal["auto"], True, id="bool-union"),
            pytest.param(bool | Literal["auto"] | None, True, id="optional-bool-union"),
            pytest.param(int | Literal["auto"], False, id="int-union"),
            pytest.param(int, False, id="int"),
            pytest.param(_Mode | Literal["auto"], False, id="enum-union"),
        ],
    )
    def test_is_bool_scalar_type_follows_the_scalar_arm(
        self, field_type: object, expected: bool
    ) -> None:
        assert is_bool_scalar_type(_type_form(field_type)) is expected

    def test_is_bool_scalar_type_tolerates_an_unresolvable_alias(self) -> None:
        namespace: dict[str, Any] = {}
        exec("type Loop = Loop\n", namespace)  # the cycle needs lazy alias source

        assert is_bool_scalar_type(_type_form(namespace["Loop"])) is False

    def test_predicates_tolerate_an_invalid_union_without_raising(self) -> None:
        invalid = _type_form(int | Literal["1"])

        assert is_non_string_scalar_type(invalid) is False
        assert is_literal_or_enum_type(invalid) is False
        assert matches_declared_member(invalid, "1") is False


class TestDisjointLiteralUnionLoading:
    """The loading pipeline reaches the union contract end to end."""

    def test_required_union_loads_members_and_scalar_values(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field()

        assert Config.load_from_dict({"WORKER": "auto"}).worker == "auto"
        assert Config.load_from_dict({"WORKER": "4"}).worker == 4

    def test_optional_union_blank_value_loads_as_none(self) -> None:
        class Config(DotEnvConfig):
            interval: timedelta | Literal["never"] | None = Field()

        assert Config.load_from_dict({"INTERVAL": "never"}).interval == "never"
        assert Config.load_from_dict({"INTERVAL": ""}).interval is None
        assert Config.load_from_dict({}).interval is None

    def test_enum_scalar_union_loads_the_enum_member(self) -> None:
        class Config(DotEnvConfig):
            mode: _Mode | Literal["auto"] = Field(default="auto")

        assert Config.load_from_dict({"MODE": "red"}).mode is _Mode.RED
        assert Config.load_from_dict({}).mode == "auto"

    def test_collection_field_loads_union_elements(self) -> None:
        class Config(DotEnvConfig):
            items: list[int | Literal["auto"]] = Field()

        assert Config.load_from_dict({"ITEMS": "1,auto,3"}).items == [1, "auto", 3]

    def test_a_deferred_alias_resolving_to_an_unloadable_union_fails_the_load(self) -> None:
        """A lazily evaluated alias can only become invalid after class creation.

        PEP 695 evaluates an alias body on first access, so an alias whose
        names are not yet bound when the class is created is tolerated at class
        definition; a missing variable and a typed default must not then hide
        the unloadable union it resolves to.
        """
        module = _module_from_source(
            "tests._deferred_union",
            """
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Worker = int | Literal[SENTINEL]


class Config(DotEnvConfig):
    worker: Worker = Field(default=7)


SENTINEL = 1
""",
        )

        with pytest.raises(TypeCoercionError, match="also a valid int value"):
            module.Config.load_from_dict({})

    def test_a_deferred_sensitive_alias_rejection_is_masked_and_detached(self) -> None:
        module = _module_from_source(
            "tests._deferred_sensitive_union",
            """
from datetime import date
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Day = date | Literal[PADDED]


class Config(DotEnvConfig):
    day: Day = Field(default=date(2025, 1, 15), case_sensitive=False, sensitive=True)


PADDED = " 2025-01-15 "
""",
        )

        with pytest.raises(TypeCoercionError) as exc_info:
            module.Config.load_from_dict({})

        error = exc_info.value
        assert error.value == SENSITIVE_MASK
        assert error.__cause__ is None
        assert error.__context__ is None
        assert "2025-01-15" not in str(error)

    @pytest.mark.parametrize("surface", ["load", "direct-coercion", "typed-override"])
    def test_an_unresolvable_sensitive_alias_does_not_render_literal_members(
        self, surface: str
    ) -> None:
        module = _module_from_source(
            "tests._unresolvable_sensitive_union",
            """
from dotenvmodel import DotEnvConfig, Field

type Worker = "int | Literal['hunter2-secret']"


class Config(DotEnvConfig):
    worker: Worker = Field(default=7, sensitive=True)
""",
        )

        with pytest.raises(TypeCoercionError) as exc_info:
            if surface == "load":
                module.Config.load_from_dict({})
            elif surface == "direct-coercion":
                coerce_value("worker", "7", module.Worker, "WORKER", Field(sensitive=True))
            else:
                module.Config.load(
                    read_dotfiles=False,
                    read_environ=False,
                    overrides={"worker": 7},
                )

        error = exc_info.value
        assert "hunter2-secret" not in str(error)
        assert "details were redacted because the field is sensitive" in str(error)
        assert error.__cause__ is None
        assert error.__context__ is None

    @pytest.mark.parametrize(
        "declaration",
        ["Literal[FIRST, SECOND]", "Literal[FIRST] | Literal[SECOND]"],
        ids=["combined", "split"],
    )
    def test_a_deferred_literal_casefold_collision_fails_the_load(self, declaration: str) -> None:
        module = _module_from_source(
            "tests._deferred_literal_union",
            f"""
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Level = {declaration}


class Config(DotEnvConfig):
    level: Level = Field(default="Dev", case_sensitive=False)


FIRST = "Dev"
SECOND = "dev"
""",
        )

        with pytest.raises(TypeCoercionError, match="indistinguishable"):
            module.Config.load_from_dict({})

    @pytest.mark.parametrize(
        ("options", "expected"),
        [
            ("min_length=2", "cannot carry it"),
            ("max_length=2", "cannot carry it"),
            ("min_items=1", "cannot carry it"),
            ("uuid_version=4", "cannot carry it"),
            ("require_exists=True", "cannot carry it"),
            ("finite=True", "not supported for type"),
            ("require_file=True", "not a supported Path-containing annotation"),
            ('resolve_relative_to="env_dir"', "not a supported Path-containing annotation"),
        ],
    )
    def test_a_deferred_declaration_is_judged_like_a_direct_one(
        self, options: str, expected: str
    ) -> None:
        """A declaration class definition could not check is checked at load.

        The alias body is only resolvable after the class exists, so every
        declaration guard skipped this field; a default-only load must still
        reject exactly what the same options on the direct annotation reject.
        """
        module = _module_from_source(
            "tests._deferred_constraint_union",
            f"""
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Worker = Scalar | Literal["auto"]


class Config(DotEnvConfig):
    worker: Worker = Field(default="auto", {options})


Scalar = int
""",
        )

        with pytest.raises(TypeCoercionError, match=expected):
            module.Config.load_from_dict({})

    @pytest.mark.parametrize(
        ("options", "source", "expected"),
        [
            ("case_sensitive=False", {"WORKER": "AUTO"}, "auto"),
            ("ge=0", {"WORKER": "3"}, 3),
        ],
        ids=["case-insensitive", "scalar-bound"],
    )
    def test_a_deferred_declaration_accepts_what_the_direct_form_accepts(
        self, options: str, source: dict[str, str], expected: object
    ) -> None:
        """The load-time check judges the declaration, not the resolved policy.

        A case-insensitive match on a plain-string sentinel and a bound on the
        ``int`` arm are both valid declarations, so the deferred form must load
        them — including under the default class policies, where ``finite``
        resolves to a real value that no explicit ``Field(finite=...)`` asked
        for.
        """
        module = _module_from_source(
            "tests._accepted_deferred_union",
            f"""
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Worker = Scalar | Literal["auto"]


class Config(DotEnvConfig):
    worker: Worker = Field(default="auto", {options})


Scalar = int
""",
        )

        assert module.Config.load_from_dict(source).worker == expected

    def test_a_deferred_declaration_is_checked_on_a_typed_override(self) -> None:
        """A typed override never reaches the raw-string pipeline's check."""
        module = _module_from_source(
            "tests._deferred_constraint_override",
            """
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Worker = Scalar | Literal["auto"]


class Config(DotEnvConfig):
    worker: Worker = Field(default="auto", min_length=2)


Scalar = int
""",
        )

        with pytest.raises(TypeCoercionError, match="cannot carry it"):
            module.Config.load(read_dotfiles=False, read_environ=False, overrides={"worker": 7})

    def test_an_inherited_deferred_declaration_is_checked_on_a_subclass_load(self) -> None:
        module = _module_from_source(
            "tests._inherited_deferred_constraint",
            """
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Worker = Scalar | Literal["auto"]


class Base(DotEnvConfig):
    worker: Worker = Field(default="auto", min_length=2)


class Config(Base):
    pass


Scalar = int
""",
        )

        with pytest.raises(TypeCoercionError, match="cannot carry it"):
            module.Config.load_from_dict({})

    @pytest.mark.parametrize(
        "surface",
        ["dict", "environment", "explicit-override"],
        ids=["dict-inactive", "environment-inactive", "explicitly-deactivated"],
    )
    def test_a_deferred_declaration_is_checked_when_its_section_stays_inactive(
        self, surface: str
    ) -> None:
        """An optional section that never activates would hide the defect."""
        module = _module_from_source(
            "tests._deferred_constraint_section",
            """
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Worker = Scalar | Literal["auto"]


class Section(DotEnvConfig):
    worker: Worker = Field(default="auto", min_length=2, sensitive=True)


class Config(DotEnvConfig):
    section: Section | None = Field(default=None)


Scalar = int
""",
        )

        with pytest.raises(TypeCoercionError) as exc_info:
            if surface == "dict":
                module.Config.load_from_dict({})
            else:
                module.Config.load(
                    read_dotfiles=False,
                    read_environ=False,
                    overrides={"section": None} if surface == "explicit-override" else None,
                )

        error = exc_info.value
        assert error.value == SENSITIVE_MASK
        assert "<sensitive>" in str(error)
        assert error.__cause__ is None
        assert error.__context__ is None

    def test_with_overrides_checks_a_deferred_declaration_when_deactivating_a_section(self) -> None:
        """Clearing a loaded section must not bypass the declaration scan."""
        module = _module_from_source(
            "tests._deferred_constraint_copy_section",
            """
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Worker = Scalar | Literal["auto"]


class Section(DotEnvConfig):
    worker: Worker = Field(default="auto", min_length=2)


class Config(DotEnvConfig):
    section: Section | None = Field(default=None)
""",
        )
        config = module.Config.load(
            read_dotfiles=False,
            read_environ=False,
            overrides={"section": None},
        )
        assert config.section is None

        module.__dict__["Scalar"] = int
        with pytest.raises(TypeCoercionError, match="cannot carry it"):
            config.with_overrides({"section": None})

    @pytest.mark.parametrize(
        "order",
        ["unresolved-first", "invalid-first"],
        ids=["unresolved-first", "invalid-first"],
    )
    @pytest.mark.parametrize(
        "surface",
        ["load-override", "with-overrides"],
        ids=["load-override", "with-overrides"],
    )
    def test_deactivating_a_section_checks_all_leaves_despite_an_unresolved_sibling(
        self, order: str, surface: str
    ) -> None:
        """One still-unresolvable leaf alias must not skip sibling declaration checks."""
        fields_body = (
            "    broken: UnresolvedAlias = Field(default=None)\n"
            '    worker: Worker = Field(default="auto", min_length=2)\n'
            if order == "unresolved-first"
            else '    worker: Worker = Field(default="auto", min_length=2)\n'
            "    broken: UnresolvedAlias = Field(default=None)\n"
        )
        module = _module_from_source(
            f"tests._deactivated_order_{order.replace('-', '_')}_{surface.replace('-', '_')}",
            f"""
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type UnresolvedAlias = MissingType | None
type Worker = Scalar | Literal["auto"]


class Section(DotEnvConfig):
{fields_body}

class Config(DotEnvConfig):
    section: Section | None = Field(default=None)
""",
        )

        if surface == "load-override":
            module.__dict__["Scalar"] = int
            with pytest.raises(TypeCoercionError, match="cannot carry it"):
                module.Config.load(
                    read_dotfiles=False,
                    read_environ=False,
                    overrides={"section": None},
                )
        else:
            config = module.Config.load(
                read_dotfiles=False,
                read_environ=False,
                overrides={"section": None},
            )
            assert config.section is None
            module.__dict__["Scalar"] = int
            with pytest.raises(TypeCoercionError, match="cannot carry it"):
                config.with_overrides({"section": None})

    @pytest.mark.parametrize(
        ("option_expr", "error_pattern"),
        [
            ("finite=True", r"finite"),
            ("case_sensitive=False", r"case_sensitive"),
            ("require_file=True", r"require_file"),
            ("ge=1", r"ge"),
        ],
        ids=["finite", "case_sensitive", "require_file", "ge"],
    )
    def test_direct_and_deferred_section_fields_reject_unsupported_options_consistently(
        self, option_expr: str, error_pattern: str
    ) -> None:
        """Deferred nested-section aliases enforce the same declaration guards as direct ones."""
        with pytest.raises(TypeError, match=error_pattern):
            _module_from_source(
                f"tests._direct_section_guard_{option_expr.split('=')[0]}",
                f"""
from dotenvmodel import DotEnvConfig, Field


class CacheSection(DotEnvConfig):
    host: str = Field(default="localhost")


class Config(DotEnvConfig):
    cache: CacheSection | None = Field(default=None, {option_expr})
""",
            )

        module = _module_from_source(
            f"tests._deferred_section_guard_{option_expr.split('=')[0]}",
            f"""
from dotenvmodel import DotEnvConfig, Field

type LateCache = CacheSection | None


class Config(DotEnvConfig):
    cache: LateCache = Field(default=None, {option_expr})


class CacheSection(DotEnvConfig):
    host: str = Field(default="localhost")
""",
        )

        # Default load (inactive and active), mapping override, and explicit deactivation.
        with pytest.raises(TypeCoercionError, match=error_pattern):
            module.Config.load(read_dotfiles=False, read_environ=False)
        with pytest.raises(TypeCoercionError, match=error_pattern):
            module.Config.load_from_dict({})
        with pytest.raises(TypeCoercionError, match=error_pattern):
            module.Config.load_from_dict({"HOST": "redis"})
        with pytest.raises(TypeCoercionError, match=error_pattern):
            module.Config.load(
                read_dotfiles=False,
                read_environ=False,
                overrides={"cache": {"host": "redis"}},
            )
        with pytest.raises(TypeCoercionError, match=error_pattern):
            module.Config.load(
                read_dotfiles=False,
                read_environ=False,
                overrides={"cache": None},
            )

    @pytest.mark.parametrize(
        ("option_expr", "error_pattern"),
        [
            ("finite=True", r"finite"),
            ("case_sensitive=False", r"case_sensitive"),
            ("require_file=True", r"require_file"),
            ("ge=1", r"ge"),
        ],
        ids=["finite", "case_sensitive", "require_file", "ge"],
    )
    def test_nested_deferred_section_field_is_checked_across_inactive_and_with_overrides_routes(
        self, option_expr: str, error_pattern: str
    ) -> None:
        """Nested deferred section fields fail on inactive loads and with_overrides() routes."""
        module = _module_from_source(
            f"tests._nested_deferred_section_guard_{option_expr.split('=')[0]}",
            f"""
from dotenvmodel import DotEnvConfig, Field

type LateCache = CacheSection | None


class Outer(DotEnvConfig):
    cache: LateCache = Field(default=None, {option_expr})


class Config(DotEnvConfig):
    outer: Outer | None = Field(default=None)
""",
        )

        # Explicit deactivation succeeds while LateCache is still unbound.
        config = module.Config.load(
            read_dotfiles=False,
            read_environ=False,
            overrides={"outer": None},
        )
        assert config.outer is None

        # Once CacheSection is bound, every route through Outer must reject Outer.cache.
        class CacheSection(DotEnvConfig):
            host: str = Field(default="localhost")

        module.__dict__["CacheSection"] = CacheSection

        with pytest.raises(TypeCoercionError, match=error_pattern):
            module.Config.load_from_dict({})
        with pytest.raises(TypeCoercionError, match=error_pattern):
            config.with_overrides({"outer": None})
        with pytest.raises(TypeCoercionError, match=error_pattern):
            config.with_overrides({"outer": {"cache": {"host": "redis"}}})

    def test_deactivating_a_section_recurses_into_nested_sections_past_unresolved_siblings(
        self,
    ) -> None:
        """Unresolved outer leaves do not block declaration checks inside nested sections."""
        module = _module_from_source(
            "tests._deactivated_nested_section_walk",
            """
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type UnresolvedAlias = MissingType | None
type Worker = Scalar | Literal["auto"]


class Inner(DotEnvConfig):
    worker: Worker = Field(default="auto", min_length=2)


class Outer(DotEnvConfig):
    broken: UnresolvedAlias = Field(default=None)
    inner: Inner | None = Field(default=None)


class Config(DotEnvConfig):
    outer: Outer | None = Field(default=None)
""",
        )

        config = module.Config.load(
            read_dotfiles=False,
            read_environ=False,
            overrides={"outer": None},
        )
        assert config.outer is None

        module.__dict__["Scalar"] = int
        with pytest.raises(TypeCoercionError, match="cannot carry it"):
            module.Config.load(
                read_dotfiles=False,
                read_environ=False,
                overrides={"outer": None},
            )
        with pytest.raises(TypeCoercionError, match="cannot carry it"):
            config.with_overrides({"outer": None})

    def test_unresolved_forward_alias_resolves_cleanly_once_defined(self) -> None:
        """A first-load alias failure is never cached once the target name is bound."""
        module = _module_from_source(
            "tests._late_bound_alias",
            """
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Worker = LateScalar | Literal["auto"]


class Config(DotEnvConfig):
    worker: Worker = Field(default="auto")
""",
        )

        with pytest.raises(TypeCoercionError, match="could not evaluate type alias 'Worker'"):
            module.Config.load_from_dict({"WORKER": "4"})

        module.__dict__["LateScalar"] = int
        assert module.Config.load_from_dict({"WORKER": "4"}).worker == 4
        assert module.Config.load_from_dict({"WORKER": "auto"}).worker == "auto"


class TestDisjointLiteralUnionBlankValues:
    """Blank and whitespace-only values keep each union arm's own contract."""

    def test_a_declared_whitespace_member_loads_verbatim(self) -> None:
        class Config(DotEnvConfig):
            value: int | Literal["   "] = Field()

        assert Config.load_from_dict({"VALUE": "   "}).value == "   "

    def test_unmatched_whitespace_resolves_the_scalar_arm_default(self) -> None:
        class Config(DotEnvConfig):
            value: int | Literal["auto"] = Field(default=5)

        assert Config.load_from_dict({"VALUE": "   "}).value == 5
        assert Config.load_from_dict({"VALUE": ""}).value == 5
        assert Config.load_from_dict({}).value == 5

    def test_unmatched_whitespace_fails_a_required_scalar_arm(self) -> None:
        class Config(DotEnvConfig):
            value: int | Literal["auto"] = Field()

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"VALUE": "   "})
        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"VALUE": ""})

    def test_a_bool_arm_treats_blank_and_whitespace_as_unset(self) -> None:
        class Config(DotEnvConfig):
            value: bool | Literal["auto"] = Field(default=True)

        assert Config.load_from_dict({"VALUE": ""}).value is True
        assert Config.load_from_dict({"VALUE": "   "}).value is True

    def test_a_bool_arm_blank_value_fails_a_required_field(self) -> None:
        class Config(DotEnvConfig):
            value: bool | Literal["auto"] = Field()

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"VALUE": ""})

    def test_a_declared_empty_bool_member_loads_verbatim(self) -> None:
        class Config(DotEnvConfig):
            value: bool | Literal[""] = Field()

        assert Config.load_from_dict({"VALUE": ""}).value == ""

    def test_an_optional_bool_arm_maps_blank_to_none(self) -> None:
        class Config(DotEnvConfig):
            value: bool | Literal["auto"] | None = Field(default=False)

        assert Config.load_from_dict({"VALUE": ""}).value is None
        assert Config.load_from_dict({"VALUE": "   "}).value is None


class TestDisjointLiteralUnionEntryPoints:
    """Every loading entry point carries the union contract end to end."""

    def test_load_adopts_both_arms_from_overrides(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default=1)
            items: list[int | Literal["auto"]] = Field(default_factory=list)

        raw = Config.load(
            read_dotfiles=False,
            read_environ=False,
            overrides={"worker": "auto", "items": [1, "auto"]},
        )
        typed = Config.load(
            read_dotfiles=False,
            read_environ=False,
            overrides={"worker": 4, "items": [4, "auto"]},
        )

        assert raw.worker == "auto"
        assert raw.items == [1, "auto"]
        assert typed.worker == 4
        assert typed.items == [4, "auto"]

    def test_reload_adopts_raw_and_scalar_overrides(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default=1)

        config = Config.load(read_dotfiles=False, read_environ=False)

        config.reload(read_dotfiles=False, read_environ=False, overrides={"worker": "auto"})
        assert config.worker == "auto"

        config.reload(read_dotfiles=False, read_environ=False, overrides={"worker": 4})
        assert config.worker == 4

    def test_with_overrides_adopts_both_arms(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default=1)
            items: list[int | Literal["auto"]] = Field(default_factory=list)

        config = Config.load(read_dotfiles=False, read_environ=False)
        derived = config.with_overrides(worker="auto", items=[1, "auto"])

        assert derived.worker == "auto"
        assert derived.items == [1, "auto"]
        assert config.worker == 1

    def test_load_field_resolves_either_arm(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default=1)

        assert (
            Config.load_field("worker", environ={"WORKER": "auto"}, read_dotfiles=False) == "auto"
        )
        assert Config.load_field("worker", environ={"WORKER": "4"}, read_dotfiles=False) == 4
        assert Config.load_field("worker", environ={}, read_dotfiles=False) == 1

    def test_choices_never_respell_a_declared_member(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(choices=["AUTO"], case_sensitive=False)

        assert Config.load_from_dict({"WORKER": "auto"}).worker == "auto"
        assert Config.load_from_dict({"WORKER": "AUTO"}).worker == "auto"

    def test_choices_still_apply_to_both_arms(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(choices=[1, 2])

        assert Config.load_from_dict({"WORKER": "1"}).worker == 1
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"WORKER": "auto"})
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"WORKER": "3"})

    def test_a_sensitive_union_coercion_error_masks_the_value(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(sensitive=True)

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"WORKER": "hunter2"})

        error = exc_info.value
        assert error.value == SENSITIVE_MASK
        assert error.__cause__ is None
        assert error.__context__ is None
        assert "hunter2" not in str(error)

    def test_a_sensitive_union_choice_failure_masks_the_value(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["hunter2"] = Field(choices=[1], sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"WORKER": "hunter2"})

        error = exc_info.value
        assert error.value == SENSITIVE_MASK
        assert error.__cause__ is None
        assert error.__context__ is None
        assert "hunter2" not in str(error)


class TestDisjointLiteralUnionMultipleOf:
    """A step constrains the numeric scalar arm, never the declared sentinels."""

    @pytest.mark.parametrize(
        ("field_type", "step", "raw", "expected"),
        [
            pytest.param(int | Literal["auto"], 2, "4", 4, id="int"),
            pytest.param(float | Literal["off"], 0.1, "0.5", 0.5, id="float"),
            pytest.param(
                Decimal | Literal["off"], Decimal("0.01"), "0.20", Decimal("0.20"), id="decimal"
            ),
            pytest.param(int | Literal["auto"] | None, 3, "6", 6, id="optional-int"),
        ],
    )
    def test_a_numeric_scalar_arm_loads_a_multiple(
        self, field_type: Any, step: int | float | Decimal, raw: str, expected: Any
    ) -> None:
        config_cls = _declaring_config(field_type, Field(default="auto", multiple_of=step))

        assert config_cls.load_from_dict({"VALUE": raw}).dict()["value"] == expected

    @pytest.mark.parametrize(
        ("field_type", "step", "raw"),
        [
            pytest.param(int | Literal["auto"], 2, "5", id="int"),
            pytest.param(float | Literal["off"], 0.1, "0.55", id="float"),
            pytest.param(Decimal | Literal["off"], Decimal("0.01"), "0.201", id="decimal"),
        ],
    )
    def test_a_numeric_arm_still_rejects_a_non_multiple(
        self, field_type: Any, step: int | float | Decimal, raw: str
    ) -> None:
        config_cls = _declaring_config(field_type, Field(default="auto", multiple_of=step))

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"VALUE": raw})

        assert exc_info.value.constraint == f"multiple_of={step}"

    @pytest.mark.parametrize(
        ("field_type", "sentinel"),
        [
            pytest.param(int | Literal["auto"], "auto", id="int"),
            pytest.param(float | Literal["off"], "off", id="float"),
            pytest.param(Decimal | Literal["off"], "off", id="decimal"),
        ],
    )
    def test_declared_sentinels_bypass_the_step(self, field_type: Any, sentinel: str) -> None:
        """A sentinel is a declared constant, not a numeric value to divide."""
        config_cls = _declaring_config(field_type, Field(default=sentinel, multiple_of=2))

        assert config_cls.load_from_dict({"VALUE": sentinel}).dict()["value"] == sentinel

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(bool | Literal["auto"], id="bool"),
            pytest.param(timedelta | Literal["never"], id="timedelta"),
            pytest.param(UUID | Literal["auto"], id="uuid"),
        ],
    )
    def test_a_non_numeric_scalar_arm_is_rejected(self, field_type: Any) -> None:
        with pytest.raises(TypeError, match="cannot carry an exact divisibility check"):
            _declaring_config(field_type, Field(default="auto", multiple_of=2))

    def test_a_deferred_alias_is_accepted_when_its_scalar_arm_is_numeric(self) -> None:
        module = _module_from_source(
            "tests._deferred_multiple_of_numeric",
            """
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Worker = Scalar | Literal["auto"]


class Config(DotEnvConfig):
    worker: Worker = Field(default="auto", multiple_of=2)


Scalar = int
""",
        )

        assert module.Config.load_from_dict({"WORKER": "4"}).worker == 4
        assert module.Config.load_from_dict({"WORKER": "auto"}).worker == "auto"
        with pytest.raises(ConstraintViolationError) as exc_info:
            module.Config.load_from_dict({"WORKER": "5"})
        assert exc_info.value.constraint == "multiple_of=2"

    def test_a_deferred_alias_is_rejected_when_its_scalar_arm_is_not_numeric(self) -> None:
        module = _module_from_source(
            "tests._deferred_multiple_of_temporal",
            """
from datetime import timedelta
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Worker = Scalar | Literal["auto"]


class Config(DotEnvConfig):
    worker: Worker = Field(default="auto", multiple_of=2)


Scalar = timedelta
""",
        )

        with pytest.raises(TypeCoercionError, match="cannot carry an exact divisibility check"):
            module.Config.load_from_dict({})
