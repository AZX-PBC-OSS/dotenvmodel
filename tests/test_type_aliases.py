"""Behavioural coverage for PEP 695 and ``typing_extensions`` type aliases.

A type alias must be transparent everywhere a field's declared annotation is
inspected: loading and coercion, optionality, sensitive-value redaction, the
schema walk, and describe rendering. These tests drive the public entry points
(``load``/``load_from_dict``, ``coerce_value``, ``describe``, strict unknown-key
scanning) instead of the resolver, so a missing consumer of alias resolution
fails here rather than only in the resolver's own unit tests.
"""

import collections.abc
import sys
import typing
from datetime import date
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from pathlib import Path
from typing import Annotated, Any, Concatenate, Literal, TypeVar

import pytest
import typing_extensions

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    DotEnvModelError,
    Field,
    Json,
    MissingFieldError,
    PostgresDsn,
    SecretStr,
    TypeAliasResolutionError,
    TypeCoercionError,
    UnknownFieldError,
    describe_configs,
    generate_env_example,
)
from dotenvmodel._schema import iter_section_classes
from dotenvmodel.coercion import (
    coerce_value,
    is_date_type,
    is_literal_or_enum_type,
    is_non_string_scalar_type,
    is_string_like_type,
    matches_declared_member,
    unwrap_optional,
)
from dotenvmodel.describe import describe_class
from dotenvmodel.describe.formatters import format_type_name
from dotenvmodel.exceptions import TypeAliasResolutionError as ExceptionsTypeAliasResolutionError
from dotenvmodel.types import coerce_json, contains_sensitive_type, is_sensitive_type
from tests.conftest import assert_secret_absent_from_chain


class Region(StrEnum):
    US = "us"
    EU = "eu"


class Status(IntEnum):
    OK = 200
    FAIL = 500


class SecretChoice(Enum):
    TOKEN = SecretStr("hunter2")


type Port = int
type MaybePort = int | None
type PortChain = Port
type ReleaseDate = date
type RegionAlias = Region
type StatusAlias = Status
type SecretChoiceAlias = Literal[SecretChoice.TOKEN]
type Mode = Literal["fast", "slow"]
type NumericChoice = Literal[2, 3]
type Swap[A, B] = dict[B, A]
type Id[T] = T
type Const[T] = int
type FixedList[T] = list[str]
type JustNone = None
type Callback[**P] = collections.abc.Callable[P, str]
type PrefixedCallback[**P] = collections.abc.Callable[Concatenate[int, P], str]
type BareCallable = typing.Callable
type PortPair = tuple[Port, Port]
type ApiKey = SecretStr
type DatabaseDsn = PostgresDsn
type DsnList = list[PostgresDsn]
type JsonDict = dict[str, int]
type JsonValue = str | int | list[JsonValue] | dict[str, JsonValue]
type JsonPayload = Json[dict[str, str]]
type JsonShape[T] = Json[T]
type FixedJson[T] = Json[dict[str, str]]
type MaybeValue[T] = T | None
type Wrapper[T] = list[T]
type VariadicAlias[*Ts] = tuple[*Ts]

# A structural cycle is a legitimate recursive annotation; loading it must
# surface a clear coercion failure rather than a hang or RecursionError.
type TreeCycle = int | list[TreeCycle]
type SecretCycle = SecretStr | list[SecretCycle]

# Direct, mutual and polymorphic alias recursion is always a declaration
# defect. Type checkers reject the declaration itself, so these are built from
# source: the runtime behaviour (PEP 695 evaluates alias bodies lazily) is what
# is under test, and the checker's real findings elsewhere stay unsuppressed.
_invalid_aliases: dict[str, Any] = {"Id": Id}
exec(
    "type SelfCycle = SelfCycle\n"
    "type FirstCycle = SecondCycle\n"
    "type SecondCycle = FirstCycle\n"
    "type Grow[T] = Grow[list[T]]\n"
    "type BadArity = Id[int, str]\n"
    "type Broken = UndefinedAliasTarget\n",
    _invalid_aliases,
)
SelfCycle = _invalid_aliases["SelfCycle"]
FirstCycle = _invalid_aliases["FirstCycle"]
Grow = _invalid_aliases["Grow"]
BadArity = _invalid_aliases["BadArity"]
Broken = _invalid_aliases["Broken"]

# The ``typing_extensions`` class is a distinct TypeAliasType from the stdlib
# one on 3.12-3.14; the explicit assignments exercise that class (UP040's
# ``type`` statement would only ever build the stdlib class).
extensions_port_alias = typing_extensions.TypeAliasType("extensions_port_alias", int)  # noqa: UP040
extensions_type_param = TypeVar("extensions_type_param")
extensions_id_alias = typing_extensions.TypeAliasType(  # noqa: UP040
    "extensions_id_alias",
    extensions_type_param,
    type_params=(extensions_type_param,),
)

# PEP 696 parameter defaults via typing_extensions run on Python 3.12+ without skips.
_default_int = typing_extensions.TypeVar("_default_int", default=int)
extensions_defaulted_list = typing_extensions.TypeAliasType(
    "extensions_defaulted_list",
    list[_default_int],
    type_params=(_default_int,),
)
_key_var = typing_extensions.TypeVar("_key_var")
_val_default_str = typing_extensions.TypeVar("_val_default_str", default=str)
extensions_partial_pair = typing_extensions.TypeAliasType(
    "extensions_partial_pair",
    dict[_key_var, _val_default_str],
    type_params=(_key_var, _val_default_str),
)
_first_var = typing_extensions.TypeVar("_first_var")
_second_same = typing_extensions.TypeVar("_second_same", default=_first_var)
extensions_chained_pair = typing_extensions.TypeAliasType(
    "extensions_chained_pair",
    tuple[_first_var, _second_same],
    type_params=(_first_var, _second_same),
)
_elem_var = typing_extensions.TypeVar("_elem_var")
_wrapped_default = typing_extensions.TypeVar("_wrapped_default", default=list[_elem_var])
extensions_wrapped_pair = typing_extensions.TypeAliasType(
    "extensions_wrapped_pair",
    tuple[_elem_var, _wrapped_default],
    type_params=(_elem_var, _wrapped_default),
)
_req_a = typing_extensions.TypeVar("_req_a")
_req_b = typing_extensions.TypeVar("_req_b")
_opt_c = typing_extensions.TypeVar("_opt_c", default=str)
extensions_two_req_one_opt = typing_extensions.TypeAliasType(
    "extensions_two_req_one_opt",
    tuple[_req_a, _req_b, _opt_c],
    type_params=(_req_a, _req_b, _opt_c),
)
_default_params = typing_extensions.ParamSpec("_default_params", default=[int, str])
extensions_defaulted_cb = typing_extensions.TypeAliasType(
    "extensions_defaulted_cb",
    collections.abc.Callable[_default_params, bool],
    type_params=(_default_params,),
)
_head_var = typing_extensions.TypeVar("_head_var")
_chained_params = typing_extensions.ParamSpec("_chained_params", default=[_head_var, str])
extensions_chained_cb = typing_extensions.TypeAliasType(
    "extensions_chained_cb",
    collections.abc.Callable[_chained_params, bool],
    type_params=(_head_var, _chained_params),
)


class AliasDatabase(DotEnvConfig):
    """Nested section reached through an alias in the configs below."""

    env_prefix = "ALIAS_DB_"
    host: str = Field(default="localhost")
    port: Port = Field(default=5432)


type AliasDatabaseSection = AliasDatabase
type MaybeAliasDatabase = AliasDatabaseSection | None


class AliasApp(DotEnvConfig):
    env_prefix = "ALIAS_APP_"
    db: AliasDatabaseSection = Field(default_factory=AliasDatabase)


class StrictAliasApp(DotEnvConfig):
    env_prefix = "ALIAS_APP_"
    extra_policy = "forbid"
    db: AliasDatabaseSection = Field(default_factory=AliasDatabase)


class AliasPolicySection(DotEnvConfig):
    """Section reached through an alias; it declares no policies of its own."""

    env_prefix = "ALIAS_POLICY_"
    name: str = Field()
    api_key: SecretStr = Field()
    from_default: str = Field(default="${BASE}/v1")


type AliasPolicyAlias = AliasPolicySection


class AliasPolicyMiddle(DotEnvConfig):
    section: AliasPolicyAlias = Field(default_factory=AliasPolicySection)


type AliasPolicyMiddleAlias = AliasPolicyMiddle


class AliasPolicyApp(DotEnvConfig):
    strip_strings = True
    url_unquote_secrets = False
    interpolate_values = False
    middle: AliasPolicyMiddleAlias = Field(default_factory=AliasPolicyMiddle)


class TestAliasCoercion:
    """Aliased annotations load exactly like the annotations they stand for."""

    def test_plain_alias_loads_like_its_underlying_type(self) -> None:
        class Config(DotEnvConfig):
            port: Port = Field()

        config = Config.load_from_dict({"PORT": "8080"})

        assert config.port == 8080
        assert type(config.port) is int

    def test_environment_load_expands_alias(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "ALIASLOAD_"
            port: Port = Field()

        monkeypatch.setenv("ALIASLOAD_PORT", "9090")

        assert Config.load(env_dir=tmp_path).port == 9090

    def test_chained_alias_loads_like_its_underlying_type(self) -> None:
        class Config(DotEnvConfig):
            port: PortChain = Field()

        assert Config.load_from_dict({"PORT": "8081"}).port == 8081

    def test_aliased_date_coerces(self) -> None:
        class Config(DotEnvConfig):
            released: ReleaseDate = Field()

        assert Config.load_from_dict({"RELEASED": "2025-01-15"}).released == date(2025, 1, 15)

    def test_typing_extensions_alias_loads_like_its_underlying_type(self) -> None:
        class Config(DotEnvConfig):
            port: extensions_port_alias = Field()

        assert Config.load_from_dict({"PORT": "8082"}).port == 8082

    def test_coerce_value_expands_alias(self) -> None:
        assert coerce_value("port", "8000", Port, "PORT") == 8000

    def test_parameterized_typing_extensions_alias_loads(self) -> None:
        class Config(DotEnvConfig):
            port: extensions_id_alias[int] = Field()

        assert Config.load_from_dict({"PORT": "8085"}).port == 8085

    def test_alias_inside_collection_and_optional(self) -> None:
        class Config(DotEnvConfig):
            ports: list[Port] = Field(default_factory=list)
            fallback: MaybePort = Field(default=None)

        config = Config.load_from_dict({"PORTS": "1,2", "FALLBACK": "3"})

        assert config.ports == [1, 2]
        assert config.fallback == 3

    def test_aliased_enum_validates_like_the_enum(self) -> None:
        class Config(DotEnvConfig):
            region: RegionAlias = Field()

        assert Config.load_from_dict({"REGION": "us"}).region is Region.US
        with pytest.raises(TypeCoercionError, match="Invalid Region value"):
            Config.load_from_dict({"REGION": "mars"})

    def test_aliased_literal_validates_like_the_literal(self) -> None:
        class Config(DotEnvConfig):
            mode: Mode = Field(default="slow")

        assert Config.load_from_dict({"MODE": "fast"}).mode == "fast"
        with pytest.raises(TypeCoercionError, match="must be one of"):
            Config.load_from_dict({"MODE": "turbo"})

    @pytest.mark.parametrize("raw", ["", "   "], ids=["empty", "whitespace_only"])
    def test_aliased_literal_blank_value_uses_default(self, raw: str) -> None:
        """Blank-value default fallback reaches through an alias to the Literal."""

        class Config(DotEnvConfig):
            mode: Mode = Field(default="slow")

        assert Config.load_from_dict({"MODE": raw}).mode == "slow"

    @pytest.mark.parametrize("raw", ["", "   "], ids=["empty", "whitespace_only"])
    def test_aliased_enum_blank_value_uses_default(self, raw: str) -> None:
        """Blank-value default fallback reaches through an alias to the Enum."""

        class Config(DotEnvConfig):
            region: RegionAlias = Field(default=Region.US)

        assert Config.load_from_dict({"REGION": raw}).region is Region.US

    def test_aliased_non_string_literal_coerces_its_members(self) -> None:
        class Config(DotEnvConfig):
            replicas: NumericChoice = Field()

        assert Config.load_from_dict({"REPLICAS": "2"}).replicas == 2
        with pytest.raises(TypeCoercionError, match="must be one of"):
            Config.load_from_dict({"REPLICAS": "4"})

    def test_aliased_non_string_literal_inside_collection_coerces(self) -> None:
        class Config(DotEnvConfig):
            replicas: list[NumericChoice] = Field(default_factory=list)

        config = Config.load_from_dict({"REPLICAS": "2,3,2"})

        assert config.replicas == [2, 3, 2]
        assert all(type(replica) is int for replica in config.replicas)

    def test_unwrap_optional_remains_importable_from_coercion(self) -> None:
        assert unwrap_optional(MaybePort) is int
        assert unwrap_optional(Port) is int


class TestAliasOptionality:
    """Optionality is decided by what an alias means, not by identity."""

    def test_optional_alias_annotation_defaults_to_none(self) -> None:
        class Config(DotEnvConfig):
            port: MaybePort

        config = Config.load_from_dict({})

        assert config.port is None
        assert Config.get_fields()["port"][1].required is False

    def test_plain_alias_annotation_stays_required(self) -> None:
        class Config(DotEnvConfig):
            port: Port

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({})

    def test_defaulted_plain_alias_uses_default_for_blank_value(self) -> None:
        class Config(DotEnvConfig):
            port: Port = Field(default=8000)

        assert Config.load_from_dict({"PORT": ""}).port == 8000

    def test_defaulted_optional_alias_keeps_none_for_blank_value(self) -> None:
        class Config(DotEnvConfig):
            port: MaybePort = Field(default=8000)

        assert Config.load_from_dict({"PORT": ""}).port is None

    def test_collection_skips_blank_items_for_plain_alias_only(self) -> None:
        class Config(DotEnvConfig):
            plain: list[Port] = Field(default_factory=list)
            optional: list[MaybePort] = Field(default_factory=list)

        config = Config.load_from_dict({"PLAIN": "1,,2", "OPTIONAL": "1,,2"})

        assert config.plain == [1, 2]
        assert config.optional == [1, None, 2]

    def test_optional_alias_accepts_none_from_validator(self) -> None:
        class Config(DotEnvConfig):
            port: MaybePort = Field(
                default=None, validator=lambda value, ctx: None if value == 1 else value
            )

        assert Config.load_from_dict({"PORT": "1"}).port is None

    def test_plain_alias_rejects_none_from_validator(self) -> None:
        class Config(DotEnvConfig):
            port: Port = Field(default=1, validator=lambda value, ctx: None)

        with pytest.raises(TypeCoercionError, match="returned None for non-optional field"):
            Config.load_from_dict({"PORT": "2"})

    def test_blank_value_is_unset_for_aliased_scalar(self) -> None:
        assert is_non_string_scalar_type(Port) is True
        assert is_non_string_scalar_type(PortChain) is True
        assert is_string_like_type(Port) is False


type AliasNames = list[str]
type AliasMaybeNames = list[str] | None
type AliasNamesByLabel = dict[str, str]
type AliasPort = int
type AliasMaybePort = int | None
type AliasAmount = Decimal


class TestAliasedDropEmptyDeclaration:
    """`Field(drop_empty=True)` follows an alias to the annotation it stands for."""

    def test_a_collection_alias_loads_with_blank_tokens_dropped(self) -> None:
        class Config(DotEnvConfig):
            names: AliasNames = Field(default_factory=list, drop_empty=True)

        assert Config.load_from_dict({"NAMES": "a,,b,"}).names == ["a", "b"]

    def test_an_optional_collection_alias_loads_with_blank_tokens_dropped(self) -> None:
        class Config(DotEnvConfig):
            names: AliasMaybeNames = Field(default=None, drop_empty=True)

        assert Config.load_from_dict({"NAMES": "a,,"}).names == ["a"]
        assert Config.load_from_dict({"NAMES": ""}).names is None

    def test_an_alias_of_an_unsupported_type_is_rejected_at_class_definition(self) -> None:
        with pytest.raises(TypeError, match=r"does not parse delimited items"):

            class Config(DotEnvConfig):
                labels: AliasNamesByLabel = Field(default_factory=dict, drop_empty=True)

    def test_a_deferred_alias_is_accepted_when_it_resolves_to_a_collection(self) -> None:
        namespace: dict[str, Any] = {"DotEnvConfig": DotEnvConfig, "Field": Field}
        exec(
            "type DeferredNames = list[DeferredElement]\n"
            "class Config(DotEnvConfig):\n"
            "    names: DeferredNames = Field(default_factory=list, drop_empty=True)\n"
            "DeferredElement = str\n",
            namespace,
        )

        assert namespace["Config"].load_from_dict({"NAMES": "a,,b"}).names == ["a", "b"]

    def test_a_deferred_alias_is_rejected_when_it_resolves_to_another_type(self) -> None:
        namespace: dict[str, Any] = {"DotEnvConfig": DotEnvConfig, "Field": Field}
        exec(
            "type DeferredLabels = dict[str, DeferredElement]\n"
            "class Config(DotEnvConfig):\n"
            "    labels: DeferredLabels = Field(default_factory=dict, drop_empty=True)\n"
            "DeferredElement = str\n",
            namespace,
        )

        with pytest.raises(TypeCoercionError, match=r"does not parse delimited items"):
            namespace["Config"].load_from_dict({})


class TestAliasedMultipleOfDeclaration:
    """`Field(multiple_of=...)` follows an alias to the annotation it stands for."""

    def test_a_numeric_alias_loads_an_exact_multiple(self) -> None:
        class Config(DotEnvConfig):
            port: AliasPort = Field(multiple_of=2)

        assert Config.load_from_dict({"PORT": "4"}).port == 4
        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"PORT": "5"})
        assert exc_info.value.constraint == "multiple_of=2"

    def test_an_optional_numeric_alias_keeps_none_exempt(self) -> None:
        class Config(DotEnvConfig):
            port: AliasMaybePort = Field(default=None, multiple_of=5)

        assert Config.load_from_dict({}).port is None
        assert Config.load_from_dict({"PORT": "10"}).port == 10

    def test_a_decimal_alias_uses_its_exact_step(self) -> None:
        class Config(DotEnvConfig):
            amount: AliasAmount = Field(multiple_of=Decimal("0.01"))

        assert Config.load_from_dict({"AMOUNT": "1.25"}).amount == Decimal("1.25")
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"AMOUNT": "1.255"})

    def test_an_alias_of_an_unsupported_type_is_rejected_at_class_definition(self) -> None:
        with pytest.raises(TypeError, match="cannot carry an exact divisibility check"):

            class Config(DotEnvConfig):
                labels: AliasNamesByLabel = Field(default_factory=dict, multiple_of=2)

    def test_a_deferred_alias_is_accepted_when_it_resolves_to_a_number(self) -> None:
        namespace: dict[str, Any] = {"DotEnvConfig": DotEnvConfig, "Field": Field}
        exec(
            "type DeferredValue = DeferredNumber\n"
            "class Config(DotEnvConfig):\n"
            "    value: DeferredValue = Field(default=0, multiple_of=2)\n"
            "DeferredNumber = int\n",
            namespace,
        )

        assert namespace["Config"].load_from_dict({"VALUE": "4"}).value == 4

    def test_a_deferred_alias_is_rejected_when_it_resolves_to_another_type(self) -> None:
        namespace: dict[str, Any] = {"DotEnvConfig": DotEnvConfig, "Field": Field}
        exec(
            "type DeferredValue = DeferredText\n"
            "class Config(DotEnvConfig):\n"
            "    value: DeferredValue = Field(default='x', multiple_of=2)\n"
            "DeferredText = str\n",
            namespace,
        )

        with pytest.raises(TypeCoercionError, match="cannot carry an exact divisibility check"):
            namespace["Config"].load_from_dict({})


class TestGenericAliases:
    """Parameterized aliases substitute their arguments by declaration order."""

    def test_identity_alias_coerces_its_argument(self) -> None:
        class Config(DotEnvConfig):
            port: Id[int] = Field()

        assert Config.load_from_dict({"PORT": "8083"}).port == 8083

    def test_reordered_parameters_apply_by_declaration_order(self) -> None:
        class Config(DotEnvConfig):
            mapping: Swap[str, int] = Field()

        # Swap[str, int] means A=str, B=int, so its body dict[B, A] is
        # dict[int, str]: keys are ints, values are strings.
        assert Config.load_from_dict({"MAPPING": "1=one,2=two"}).mapping == {1: "one", 2: "two"}

    def test_nested_specialization_coerces(self) -> None:
        class Config(DotEnvConfig):
            port: Id[Id[int]] = Field()

        assert Config.load_from_dict({"PORT": "8084"}).port == 8084

    def test_constant_alias_ignores_its_argument(self) -> None:
        class Config(DotEnvConfig):
            value: Const[str] = Field()

        assert Config.load_from_dict({"VALUE": "7"}).value == 7

    def test_parameter_unused_inside_a_container_leaves_it_unchanged(self) -> None:
        class Config(DotEnvConfig):
            items: FixedList[int] = Field(default_factory=list)

        assert Config.load_from_dict({"ITEMS": "a,b"}).items == ["a", "b"]

    def test_bare_none_alias_makes_an_optional_union(self) -> None:
        class Config(DotEnvConfig):
            count: int | JustNone = Field(default=None)

        assert Config.load_from_dict({"COUNT": "5"}).count == 5
        assert Config.load_from_dict({"COUNT": ""}).count is None

    def test_none_type_argument_becomes_an_optional(self) -> None:
        class Config(DotEnvConfig):
            count: MaybeValue[None] = Field(default=None)

        assert Config.load_from_dict({"COUNT": ""}).count is None

    def test_sibling_reuse_of_one_alias_succeeds(self) -> None:
        class Config(DotEnvConfig):
            pair: PortPair = Field()

        assert Config.load_from_dict({"PAIR": "1,2"}).pair == (1, 2)

    def test_paramspec_alias_is_rendered_expanded(self) -> None:
        class Config(DotEnvConfig):
            callback: Callback[[int, str]] = Field(default=None)

        fields = {field.field_name: field for field in describe_class(Config)[2]}

        assert fields["callback"].type_name == "Callable[[int, str], str]"

    def test_paramspec_alias_with_concatenate_is_rendered_expanded(self) -> None:
        class Config(DotEnvConfig):
            callback: PrefixedCallback[[str]] = Field(default=None)

        fields = {field.field_name: field for field in describe_class(Config)[2]}

        assert fields["callback"].type_name == "Callable[[int, str], str]"

    def test_bare_typing_callable_alias_fails_as_an_unsupported_type(self) -> None:
        assert format_type_name(BareCallable) == "Callable"
        with pytest.raises(TypeCoercionError, match="Unsupported generic type"):
            coerce_value("callback", "value", BareCallable, "CALLBACK")

    def test_type_parameter_defaults_fill_omitted_trailing_arguments(self) -> None:
        """PEP 696 parameter defaults resolve via typing_extensions on Python 3.12+."""
        # Full default (bare alias), partial default, chained defaults, and explicit override.
        assert coerce_value("nums", "1,2,3", extensions_defaulted_list, "NUMS") == [1, 2, 3]
        assert coerce_value("words", "a,b", extensions_defaulted_list[str], "WORDS") == ["a", "b"]
        assert coerce_value("pairs", "1=one,2=two", extensions_partial_pair[int], "PAIRS") == {
            1: "one",
            2: "two",
        }
        assert coerce_value("pairs", "1=10", extensions_partial_pair[int, int], "PAIRS") == {1: 10}
        assert coerce_value("pair", "4,5", extensions_chained_pair[int], "PAIR") == (4, 5)
        assert format_type_name(extensions_wrapped_pair[int]) == "tuple[int, list[int]]"
        assert format_type_name(extensions_defaulted_cb) == "Callable[[int, str], bool]"
        assert format_type_name(extensions_chained_cb[int]) == "Callable[[int, str], bool]"

        # Missing required parameter or extra arguments still raise clear resolution errors.
        too_few: Any = extensions_two_req_one_opt
        too_many: Any = extensions_defaulted_list
        with pytest.raises(TypeCoercionError, match="must be parameterized"):
            coerce_value("pairs", "1=one", extensions_partial_pair, "PAIRS")
        with pytest.raises(TypeCoercionError, match="takes 3 type argument"):
            coerce_value("triple", "1,2,3", too_few[int], "TRIPLE")
        with pytest.raises(TypeCoercionError, match="takes 1 type argument"):
            coerce_value("nums", "1", too_many[int, str], "NUMS")

        if sys.version_info >= (3, 13):
            namespace: dict[str, Any] = {}
            exec(
                "type Defaulted[T = int] = list[T]\n"
                "type PartialPair[A, B = str] = dict[A, B]\n"
                "type ChainedPair[A, B = A] = tuple[A, B]\n"
                "type BrokenDefault[T = UndefinedDefaultTarget] = list[T]\n",
                namespace,
            )
            assert coerce_value("nums", "1,2", namespace["Defaulted"], "NUMS") == [1, 2]
            assert coerce_value("nums", "a,b", namespace["Defaulted"][str], "NUMS") == ["a", "b"]
            assert coerce_value("pairs", "1=one", namespace["PartialPair"][int], "PAIRS") == {
                1: "one"
            }
            assert coerce_value("pair", "7,8", namespace["ChainedPair"][int], "PAIR") == (7, 8)
            with pytest.raises(TypeCoercionError, match="must be parameterized"):
                coerce_value("pairs", "1=one", namespace["PartialPair"], "PAIRS")
            with pytest.raises(
                TypeCoercionError, match="could not evaluate default for type parameter 'T'"
            ):
                coerce_value("nums", "1", namespace["BrokenDefault"], "NUMS")


class TestSensitiveAliases:
    """Sensitive detection and redaction see through aliases."""

    def test_aliased_secret_type_is_sensitive(self) -> None:
        assert is_sensitive_type(ApiKey) is True
        assert is_sensitive_type(DatabaseDsn) is True
        assert is_sensitive_type(MaybePort) is False

    def test_aliased_dsn_error_masks_the_value(self) -> None:
        class Config(DotEnvConfig):
            dsn: DatabaseDsn = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DSN": "notaurl-secret"})

        assert "notaurl-secret" not in str(exc_info.value)

    def test_aliased_sensitive_collection_masks_the_value(self) -> None:
        class Config(DotEnvConfig):
            dsn_list: DsnList = Field(default_factory=list)

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"DSN_LIST": "postgresql://user:password@host/db,notaurl"})

        assert "password" not in str(exc_info.value)
        assert "notaurl" not in str(exc_info.value)

    def test_aliased_secret_default_is_masked_in_describe(self) -> None:
        class Config(DotEnvConfig):
            key: ApiKey = Field(default=SecretStr("hunter2"))

        rows = describe_class(Config)[2]

        assert rows[0].default == "<secret>"
        assert "hunter2" not in rows[0].default

    def test_unresolvable_alias_fails_closed_as_sensitive(self) -> None:
        assert is_sensitive_type(SecretCycle) is True

    @pytest.mark.parametrize(
        "surface",
        [
            "describe",
            "env-example",
            "reconciled-env-example",
            "nested-reconciled-env-example",
            "section-introspection",
            "format-type-sensitive",
            "format-type-plain",
        ],
    )
    def test_unresolvable_sensitive_literal_alias_is_redacted_in_documentation(
        self, surface: str
    ) -> None:
        namespace: dict[str, Any] = {}
        exec(
            "from dotenvmodel import DotEnvConfig, Field\n"
            "type Worker = \"int | Literal['hunter2-secret']\"\n"
            "class Config(DotEnvConfig):\n"
            "    worker: Worker = Field(default=7, sensitive=True)\n"
            "class PlainConfig(DotEnvConfig):\n"
            "    worker: Worker = Field(default=7)\n"
            "class SensitiveConfig(DotEnvConfig):\n"
            "    worker: int = Field(default=7, sensitive=True)\n"
            "class SensitiveSection(DotEnvConfig):\n"
            "    worker: int = Field(default=7, sensitive=True)\n"
            "class SensitiveRoot(DotEnvConfig):\n"
            "    section: SensitiveSection = Field(default_factory=SensitiveSection)\n",
            namespace,
        )

        with pytest.raises(TypeAliasResolutionError) as exc_info:
            if surface == "describe":
                describe_configs([namespace["Config"]])
            elif surface == "env-example":
                generate_env_example(namespace["Config"])
            elif surface == "reconciled-env-example":
                generate_env_example([namespace["PlainConfig"], namespace["SensitiveConfig"]])
            elif surface == "nested-reconciled-env-example":
                generate_env_example([namespace["PlainConfig"], namespace["SensitiveRoot"]])
            elif surface == "section-introspection":
                list(iter_section_classes(namespace["Config"]))
            else:
                format_type_name(
                    namespace["Worker"],
                    mask_sensitive_values=surface == "format-type-sensitive",
                    mask_plain_values=surface == "format-type-plain",
                )

        assert "hunter2-secret" not in str(exc_info.value)
        assert "details were redacted because the field is sensitive" in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_aliased_sensitive_literal_member_masks_the_value(self) -> None:
        class Config(DotEnvConfig):
            choices: list[SecretChoiceAlias] = Field(default_factory=list)

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"CHOICES": "hunter2"})

        assert "hunter2" not in str(exc_info.value)

    def test_aliased_sensitive_literal_member_masks_a_direct_field_value(self) -> None:
        class Config(DotEnvConfig):
            choice: SecretChoiceAlias = Field()

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"CHOICE": "hunter2"})

        assert "hunter2" not in str(exc_info.value)


class TestNestedSensitiveSectionAliases:
    """A sensitively mounted section redacts its leaves' unresolved aliases."""

    def _roots(self) -> dict[str, Any]:
        namespace: dict[str, Any] = {}
        exec(
            "from dotenvmodel import DotEnvConfig, Field\n"
            "type Worker = \"int | Literal['hunter2-secret']\"\n"
            "class Section(DotEnvConfig):\n"
            "    worker: Worker = Field(default=7)\n"
            "class Root(DotEnvConfig):\n"
            "    section: Section = Field(default_factory=Section, sensitive=True)\n"
            "class OptionalRoot(DotEnvConfig):\n"
            "    section: Section | None = Field(default=None, sensitive=True)\n"
            "class PublicFirstSiblings(DotEnvConfig):\n"
            "    public: Section = Field(default_factory=Section)\n"
            "    secret: Section = Field(default_factory=Section, sensitive=True)\n"
            "class SensitiveFirstSiblings(DotEnvConfig):\n"
            "    secret: Section = Field(default_factory=Section, sensitive=True)\n"
            "    public: Section = Field(default_factory=Section)\n",
            namespace,
        )
        return namespace

    @pytest.mark.parametrize(
        "root_name",
        ["Root", "OptionalRoot", "PublicFirstSiblings", "SensitiveFirstSiblings"],
    )
    @pytest.mark.parametrize(
        "surface", ["iter_fields", "describe", "describe_fields", "env_example", "sections"]
    )
    def test_unresolved_alias_under_a_sensitive_section_is_redacted(
        self, root_name: str, surface: str
    ) -> None:
        root = self._roots()[root_name]

        with pytest.raises(TypeAliasResolutionError) as exc_info:
            if surface == "iter_fields":
                list(root.iter_fields())
            elif surface == "describe":
                root.describe()
            elif surface == "describe_fields":
                root.describe_fields()
            elif surface == "env_example":
                root.generate_env_example()
            else:
                list(iter_section_classes(root))

        assert "hunter2-secret" not in str(exc_info.value)
        assert "details were redacted because the field is sensitive" in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None


class TestNestedSensitiveSectionRuntimeAliases:
    """Runtime loads inside a sensitively mounted section redact alias details."""

    @staticmethod
    def _unresolved_alias_roots() -> dict[str, Any]:
        namespace: dict[str, Any] = {}
        exec(
            "from dotenvmodel import DotEnvConfig, Field\n"
            "type Worker = \"int | Literal['hunter2-secret']\"\n"
            "class Section(DotEnvConfig):\n"
            "    worker: Worker = Field(default=7)\n"
            "class Root(DotEnvConfig):\n"
            "    env_prefix = 'NSRA_'\n"
            "    section: Section = Field(default_factory=Section, sensitive=True)\n"
            "class OptionalRoot(DotEnvConfig):\n"
            "    env_prefix = 'NSRA_OPT_'\n"
            "    section: Section | None = Field(default=None, sensitive=True)\n"
            "class RequiredRoot(DotEnvConfig):\n"
            "    env_prefix = 'NSRA_REQ_'\n"
            "    section: Section | None = Field(..., sensitive=True)\n",
            namespace,
        )
        return namespace

    @pytest.mark.parametrize("root_name", ["Root", "OptionalRoot", "RequiredRoot"])
    def test_an_unresolved_alias_at_load_time_is_redacted(self, root_name: str) -> None:
        root = self._unresolved_alias_roots()[root_name]

        with pytest.raises(TypeCoercionError) as exc_info:
            # A required optional section with no input must take the same
            # redacted path rather than exposing the alias in its missing hint.
            root.load_from_dict({} if root_name == "RequiredRoot" else {"WORKER": "7"})

        assert "hunter2-secret" not in str(exc_info.value)
        assert "details were redacted because the field is sensitive" in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @staticmethod
    def _deferred_guard_roots() -> dict[str, Any]:
        namespace: dict[str, Any] = {"Literal": Literal}
        exec(
            "from dotenvmodel import DotEnvConfig, Field\n"
            "type DeferredUnion = DeferredScalar | Literal['secret-member']\n"
            "class Section(DotEnvConfig):\n"
            "    value: DeferredUnion = Field(starts_with='secret-prefix')\n"
            "DeferredScalar = int\n"
            "class Root(DotEnvConfig):\n"
            "    env_prefix = 'NSDG_'\n"
            "    section: Section = Field(default_factory=Section, sensitive=True)\n"
            "class OptionalRoot(DotEnvConfig):\n"
            "    env_prefix = 'NSDG_OPT_'\n"
            "    section: Section | None = Field(default=None, sensitive=True)\n",
            namespace,
        )
        return namespace

    @pytest.mark.parametrize("surface", ["active", "inactive-optional", "override-deactivated"])
    def test_a_deferred_declaration_guard_never_leaks_its_secret(self, surface: str) -> None:
        roots = self._deferred_guard_roots()
        root_name = "Root" if surface == "active" else "OptionalRoot"
        root = roots[root_name]

        with pytest.raises(TypeCoercionError) as exc_info:
            if surface == "active":
                root.load_from_dict({"VALUE": "5"})
            elif surface == "inactive-optional":
                root.load_from_dict({})
            else:
                root.load(read_dotfiles=False, read_environ=False, overrides={"section": None})

        assert_secret_absent_from_chain(
            exc_info.value, "secret-member", "secret-prefix", "starts_with='secret-prefix'"
        )
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None


class TestJsonAliases:
    """``Json[...]`` keeps its shape check when its payload type is aliased."""

    def test_aliased_json_payload_validates_shape(self) -> None:
        class Config(DotEnvConfig):
            flags: Json[JsonDict] = Field(default_factory=dict)

        assert Config.load_from_dict({"FLAGS": '{"enabled": 1}'}).flags == {"enabled": 1}
        with pytest.raises(TypeCoercionError, match="Expected JSON object"):
            Config.load_from_dict({"FLAGS": "[1, 2]"})

    def test_recursive_json_payload_parses(self) -> None:
        class Config(DotEnvConfig):
            raw: Json[dict[str, JsonValue]] = Field(default_factory=dict)

        config = Config.load_from_dict({"RAW": '{"items": [1, "two", {"three": 3}]}'})

        assert config.raw == {"items": [1, "two", {"three": 3}]}

    def test_aliased_json_type_parses(self) -> None:
        class Config(DotEnvConfig):
            payload: JsonPayload = Field(default_factory=dict)

        assert Config.load_from_dict({"PAYLOAD": '{"name": "value"}'}).payload == {"name": "value"}
        assert describe_class(Config)[2][0].type_name == "Json[dict[str, str]]"

    def test_parameterized_alias_to_json_substitutes_its_payload(self) -> None:
        class Config(DotEnvConfig):
            payload: JsonShape[dict[str, int]] = Field(default_factory=dict)

        with pytest.raises(TypeCoercionError, match="Expected JSON object"):
            Config.load_from_dict({"PAYLOAD": "[1]"})
        assert describe_class(Config)[2][0].type_name == "Json[dict[str, int]]"

    def test_parameterized_alias_to_json_allows_a_recursive_payload(self) -> None:
        class Config(DotEnvConfig):
            payload: JsonShape[JsonValue] = Field(default=None)

        config = Config.load_from_dict({"PAYLOAD": '{"items": [1, "two"]}'})

        assert config.payload == {"items": [1, "two"]}

    def test_json_body_with_an_unused_parameter_keeps_its_shape(self) -> None:
        class Config(DotEnvConfig):
            payload: FixedJson[int] = Field(default_factory=dict)

        assert Config.load_from_dict({"PAYLOAD": '{"a": "b"}'}).payload == {"a": "b"}
        assert Config.load_from_dict({"PAYLOAD": ""}).payload == {}
        with pytest.raises(TypeCoercionError, match="Expected JSON object"):
            Config.load_from_dict({"PAYLOAD": "[1]"})

    def test_directly_used_recursive_alias_fails_cleanly(self) -> None:
        class Config(DotEnvConfig):
            tree: TreeCycle = Field(default=None)

        with pytest.raises(TypeCoercionError, match="cyclic type alias"):
            Config.load_from_dict({"TREE": "1"})

    @pytest.mark.parametrize(
        "data",
        [{"VALUE": "s3cr3t"}, {"VALUE": ""}, {}],
        ids=["nonempty", "empty", "missing"],
    )
    def test_cyclic_json_payload_fails_cleanly(self, data: dict[str, str]) -> None:
        # A directly self-referential payload under Json[...] has no usable
        # shape. The declaration is built from source because the alias is a
        # runtime-only cycle, which static tools reject as an annotation.
        namespace: dict[str, Any] = {
            "DotEnvConfig": DotEnvConfig,
            "Field": Field,
            "Json": Json,
            "SelfCycle": SelfCycle,
        }
        exec(
            "class Config(DotEnvConfig):\n"
            "    value: Json[SelfCycle] = Field(default_factory=dict)\n",
            namespace,
        )

        with pytest.raises(TypeCoercionError, match="Unsupported type") as exc_info:
            namespace["Config"].load_from_dict(data)

        assert "s3cr3t" not in str(exc_info.value)

    @pytest.mark.parametrize("data", [{"VALUE": ""}, {}], ids=["empty", "missing"])
    def test_optional_cyclic_json_payload_rejects_missing_or_blank_input(
        self, data: dict[str, str]
    ) -> None:
        namespace: dict[str, Any] = {
            "DotEnvConfig": DotEnvConfig,
            "Field": Field,
            "Json": Json,
            "SelfCycle": SelfCycle,
        }
        exec(
            "class Config(DotEnvConfig):\n"
            "    value: Json[SelfCycle] | None = Field(default=None)\n",
            namespace,
        )

        with pytest.raises(TypeCoercionError, match="Unsupported type") as exc_info:
            namespace["Config"].load_from_dict(data)

        assert "VALUE" in str(exc_info.value)

    @pytest.mark.parametrize(
        "value",
        ['{"token": "s3cr3t"}', "s3cr3t"],
        ids=["valid-json", "invalid-json"],
    )
    def test_coerce_json_reports_an_unresolvable_payload_alias(self, value: str) -> None:
        with pytest.raises(TypeCoercionError, match="cyclic type alias") as exc_info:
            coerce_json(value, "value", "VALUE", expected_type=SelfCycle)

        assert "s3cr3t" not in str(exc_info.value)

    @pytest.mark.parametrize(
        ("annotation", "raw"),
        [
            ("list[Json[SelfCycle]]", "s3cr3t"),
            ("dict[str, Json[SelfCycle]]", "k=s3cr3t"),
        ],
        ids=["list", "dict"],
    )
    def test_collection_of_cyclic_json_payload_fails_closed_on_redaction(
        self, annotation: str, raw: str
    ) -> None:
        # Collections holding a Json[...] whose payload alias cannot be
        # shallow-unwrapped must fail closed as sensitive so element coercion
        # errors never echo the raw input.
        namespace: dict[str, Any] = {
            "DotEnvConfig": DotEnvConfig,
            "Field": Field,
            "Json": Json,
            "SelfCycle": SelfCycle,
        }
        exec(
            "json_self_cycle = Json[SelfCycle]\n"
            "list_json_self_cycle = list[Json[SelfCycle]]\n"
            f"class Config(DotEnvConfig):\n    value: {annotation} = Field()\n",
            namespace,
        )
        assert contains_sensitive_type(namespace["json_self_cycle"]) is True
        assert contains_sensitive_type(namespace["list_json_self_cycle"]) is True

        with pytest.raises(TypeCoercionError) as exc_info:
            namespace["Config"].load_from_dict({"VALUE": raw})

        assert "s3cr3t" not in str(exc_info.value)
        assert "s3cr3t" not in repr(exc_info.value.value)


class TestAliasedNestedConfig:
    """An aliased nested section is loaded, walked, and described like a direct one."""

    def test_aliased_optional_section_loads_only_when_a_leaf_is_set(self) -> None:
        class OptionalAliasApp(DotEnvConfig):
            env_prefix = "ALIAS_APP_"
            db: MaybeAliasDatabase = Field(default=None)

        assert OptionalAliasApp.load_from_dict({}).db is None

        config = OptionalAliasApp.load_from_dict({"ALIAS_DB_PORT": "6000"})

        assert isinstance(config.db, AliasDatabase)
        assert config.db.port == 6000

    def test_aliased_section_loads_from_dict(self) -> None:
        config = AliasApp.load_from_dict({"ALIAS_DB_PORT": "6000"})

        assert isinstance(config.db, AliasDatabase)
        assert config.db.port == 6000
        assert config.db.host == "localhost"

    def test_aliased_section_is_walked_by_describe(self) -> None:
        fields = {field.field_name: field for field in describe_class(AliasApp)[2]}

        assert fields["db.host"].env_var == "ALIAS_DB_HOST"
        assert fields["db.port"].type_name == "int"

    def test_shallow_describe_renders_aliased_section_as_one_row(self) -> None:
        rows = describe_class(AliasApp, recursive=False)[2]

        assert [row.field_name for row in rows] == ["db"]
        assert rows[0].type_name == "AliasDatabase"

    def test_strict_policy_recognises_aliased_section_variables(self) -> None:
        # The nested leaf's own prefixed name is recognised...
        assert (
            StrictAliasApp.load_from_dict({"ALIAS_DB_HOST": "db.example"}).db.host == "db.example"
        )
        # ...and a typo in that section is reported by the same walk.
        with pytest.raises(UnknownFieldError, match="ALIAS_DB_BOGUS"):
            StrictAliasApp.load_from_dict({"ALIAS_DB_BOGUS": "1"})

    def test_aliased_section_cycle_fails_instead_of_recursing(self) -> None:
        # PEP 695's lazy body makes this cycle declarable without patching the
        # schema; static checkers reject the declaration itself.
        namespace: dict[str, Any] = {"DotEnvConfig": DotEnvConfig, "Field": Field}
        exec(
            "type SectionAlias = Section\n"
            "class Section(DotEnvConfig):\n"
            "    child: SectionAlias = Field()\n",
            namespace,
        )

        with pytest.raises(ValueError, match="cyclic nested configuration: Section -> Section"):
            namespace["Section"].load_from_dict({})

    def test_aliased_section_inherits_the_parent_policies(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BASE", "resolved")

        config = AliasPolicyApp.load_from_dict(
            {"ALIAS_POLICY_NAME": "  x  ", "ALIAS_POLICY_API_KEY": "a%2Fb"}
        )

        assert config.middle.section.name == "x"
        assert config.middle.section.api_key.get_secret_value() == "a%2Fb"
        assert config.middle.section.from_default == "${BASE}/v1"

    def test_describe_renders_inherited_policies_for_an_aliased_section(self) -> None:
        constraints = {row.field_name: row.constraints for row in describe_class(AliasPolicyApp)[2]}

        assert "strip" in constraints["middle.section.name"]
        assert "url_unquote=False" in constraints["middle.section.api_key"]
        assert "interpolate=False" in constraints["middle.section.from_default"]


class TestAliasFailures:
    """Unusable aliases fail clearly through the field pipeline."""

    def test_direct_cycle_raises_coercion_error(self) -> None:
        with pytest.raises(TypeCoercionError, match="cyclic type alias 'SelfCycle'"):
            coerce_value("value", "1", SelfCycle, "VALUE")

    def test_mutual_cycle_names_the_chain(self) -> None:
        with pytest.raises(TypeCoercionError, match="FirstCycle -> SecondCycle -> FirstCycle"):
            coerce_value("value", "1", FirstCycle, "VALUE")

    def test_structural_cycle_raises_coercion_error(self) -> None:
        with pytest.raises(TypeCoercionError, match="cyclic type alias 'TreeCycle'"):
            coerce_value("value", "1", TreeCycle, "VALUE")

    def test_polymorphic_recursion_exceeds_the_depth_bound(self) -> None:
        with pytest.raises(TypeCoercionError, match="nesting exceeds"):
            coerce_value("value", "1", Grow[int], "VALUE")

    def test_unspecialized_generic_alias_raises_coercion_error(self) -> None:
        with pytest.raises(TypeCoercionError, match="must be parameterized"):
            coerce_value("value", "1", Wrapper, "VALUE")

    def test_variadic_alias_is_rejected_clearly(self) -> None:
        for application in (VariadicAlias[int], VariadicAlias[int, str]):
            with pytest.raises(
                TypeCoercionError,
                match="variadic type alias 'VariadicAlias' is not supported",
            ):
                coerce_value("value", "1,2", application, "VALUE")

    def test_generic_alias_arity_mismatch_raises_coercion_error(self) -> None:
        with pytest.raises(TypeCoercionError, match="takes 1 type argument"):
            coerce_value("value", "1", BadArity, "VALUE")

    def test_load_reports_alias_failure_as_coercion_error(self) -> None:
        class Config(DotEnvConfig):
            value: TreeCycle = Field(default=None)

        with pytest.raises(TypeCoercionError, match="cyclic type alias"):
            Config.load_from_dict({"VALUE": "1"})

    def test_optional_section_reports_a_leaf_alias_failure_as_coercion_error(self) -> None:
        class Section(DotEnvConfig):
            value: TreeCycle = Field(default=None)

        class Config(DotEnvConfig):
            section: Section | None = Field(default=None)

        with pytest.raises(TypeCoercionError, match="cyclic type alias"):
            Config.load_from_dict({})

    def test_strict_load_reports_alias_failure_as_coercion_error(self) -> None:
        class Config(DotEnvConfig):
            extra_policy = "forbid"
            value: TreeCycle = Field(default=None)

        with pytest.raises(TypeCoercionError, match="cyclic type alias") as exc_info:
            Config.load_from_dict({"VALUE": "s3cr3t"})

        assert "s3cr3t" not in str(exc_info.value)

    def test_strict_environment_load_reports_alias_failure_as_coercion_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        class Config(DotEnvConfig):
            extra_policy = "forbid"
            value: TreeCycle = Field(default=None)

        monkeypatch.setenv("VALUE", "s3cr3t")

        with pytest.raises(TypeCoercionError, match="cyclic type alias") as exc_info:
            Config.load(env_dir=tmp_path)

        assert "s3cr3t" not in str(exc_info.value)

    def test_unresolvable_alias_masks_the_reported_value(self) -> None:
        with pytest.raises(TypeCoercionError) as exc_info:
            coerce_value("value", "s3cr3t", SecretCycle, "VALUE")

        assert "s3cr3t" not in str(exc_info.value)

    def test_alias_with_an_unevaluable_body_reports_it(self) -> None:
        with pytest.raises(TypeCoercionError, match="could not evaluate type alias 'Broken'"):
            coerce_value("value", "1", Broken, "VALUE")

    def test_class_definition_tolerates_an_unresolvable_alias(self) -> None:
        # Field discovery asks about optionality at class-definition time; an
        # unresolvable alias must not turn that into a crash, only a required
        # field whose load reports the real problem.
        class Config(DotEnvConfig):
            value: TreeCycle

        assert Config.get_fields()["value"][1].required is True

    def test_class_definition_tolerates_an_unresolvable_alias_behind_a_bound(self) -> None:
        # The bound-family check resolves the annotation; an alias it cannot
        # expand must stay a load-time report, never a class-definition crash.
        class Config(DotEnvConfig):
            value: TreeCycle = Field(ge=1)

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"VALUE": "1"})

    def test_recursive_json_payload_keeps_numeric_bounds(self) -> None:
        class Config(DotEnvConfig):
            value: Json[TreeCycle] = Field(ge=1)

        assert Config.load_from_dict({"VALUE": "1"}).value == 1

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"VALUE": "0"})

        assert exc_info.value.constraint == "ge=1"

    @pytest.mark.parametrize(
        "annotation", ["Json[Broken]", "Json[Broken] | None"], ids=["required", "optional"]
    )
    def test_class_definition_tolerates_an_unresolvable_json_payload_behind_a_bound(
        self, annotation: str
    ) -> None:
        namespace: dict[str, Any] = {
            "DotEnvConfig": DotEnvConfig,
            "Field": Field,
            "Json": Json,
            "Broken": Broken,
        }
        exec(
            f"class Config(DotEnvConfig):\n    value: {annotation} = Field(ge=1)\n",
            namespace,
        )

        with pytest.raises(TypeCoercionError, match="Unsupported type"):
            namespace["Config"].load_from_dict({"VALUE": "1"})

    def test_alias_predicates_do_not_raise_on_cycles(self) -> None:
        assert is_string_like_type(SelfCycle) is False
        assert is_non_string_scalar_type(SelfCycle) is False
        assert is_date_type(SelfCycle) is False
        assert is_literal_or_enum_type(SelfCycle) is False
        assert matches_declared_member(SelfCycle, "value") is False


class TestDescribeAliases:
    """Describe renders the expanded annotation an aliased field stands for."""

    def test_plain_and_optional_alias_type_names(self) -> None:
        class Config(DotEnvConfig):
            port: Port = Field(default=8000)
            fallback: MaybePort = Field(default=None)

        fields = {field.field_name: field for field in describe_class(Config)[2]}

        assert fields["port"].type_name == "int"
        assert fields["fallback"].type_name == "int | None"

    def test_generic_alias_type_name_is_expanded(self) -> None:
        class Config(DotEnvConfig):
            mapping: Swap[str, int] = Field(default_factory=dict)

        fields = {field.field_name: field for field in describe_class(Config)[2]}

        assert fields["mapping"].type_name == "dict[int, str]"

    def test_json_payload_alias_type_name_is_expanded(self) -> None:
        class Config(DotEnvConfig):
            flags: Json[JsonDict] = Field(default_factory=dict)

        fields = {field.field_name: field for field in describe_class(Config)[2]}

        assert fields["flags"].type_name == "Json[dict[str, int]]"

    def test_recursive_json_payload_type_name_remains_renderable(self) -> None:
        class Config(DotEnvConfig):
            direct: Json[JsonValue] = Field(default_factory=dict)
            mapping: Json[dict[str, JsonValue]] = Field(default_factory=dict)
            shaped: JsonShape[JsonValue] = Field(default_factory=dict)

        fields = {field.field_name: field for field in describe_class(Config)[2]}

        assert fields["direct"].type_name == "Json[JsonValue]"
        assert fields["mapping"].type_name == "Json[dict[str, JsonValue]]"
        assert fields["shaped"].type_name == "Json[JsonValue]"

    @pytest.mark.parametrize("payload_type", ["Broken", "list[Broken]"], ids=["direct", "nested"])
    def test_unevaluable_json_payload_alias_is_not_rendered_as_valid(
        self, payload_type: str
    ) -> None:
        namespace: dict[str, Any] = {
            "DotEnvConfig": DotEnvConfig,
            "Field": Field,
            "Json": Json,
            "Broken": Broken,
        }
        exec(
            "class Config(DotEnvConfig):\n"
            f"    payload: Json[{payload_type}] = Field(default_factory=dict)\n",
            namespace,
        )

        with pytest.raises(TypeError, match="could not evaluate type alias 'Broken'"):
            namespace["Config"].describe()

    def test_annotated_alias_is_expanded_without_touching_its_metadata(self) -> None:
        assert format_type_name(Annotated[Port, "metadata"]) == "Annotated[int, metadata]"

    def test_aliased_enum_choices_are_rendered(self) -> None:
        class Config(DotEnvConfig):
            region: RegionAlias = Field(default=Region.US)
            status: StatusAlias = Field(default=Status.OK)

        fields = {field.field_name: field for field in describe_class(Config)[2]}

        assert fields["region"].constraints == "choices: us, eu"
        assert fields["status"].constraints == "choices: 200, 500"

    def test_aliased_constraint_applies_to_expanded_type(self) -> None:
        class Config(DotEnvConfig):
            port: Port = Field(default=8000, ge=1, le=65535)

        fields = {field.field_name: field for field in describe_class(Config)[2]}

        assert fields["port"].constraints == "ge=1, le=65535"

    def test_type_alias_resolution_error_public_contract_and_describe_propagation(self) -> None:
        """TypeAliasResolutionError is exported publicly and inherits DotEnvModelError and TypeError."""
        assert TypeAliasResolutionError is ExceptionsTypeAliasResolutionError
        assert issubclass(TypeAliasResolutionError, DotEnvModelError)
        assert issubclass(TypeAliasResolutionError, TypeError)

        class BrokenConfig(DotEnvConfig):
            value: TreeCycle = Field(default=None)

        for entry_point in (
            lambda: BrokenConfig.describe(),
            lambda: describe_configs([BrokenConfig]),
            lambda: BrokenConfig.generate_env_example(),
            lambda: generate_env_example(BrokenConfig),
        ):
            with pytest.raises(DotEnvModelError, match="cyclic type alias 'TreeCycle'") as exc_info:
                entry_point()
            assert isinstance(exc_info.value, TypeAliasResolutionError)
            assert isinstance(exc_info.value, TypeError)
            assert exc_info.value.is_cycle is True
            assert exc_info.value.alias_chain == ("TreeCycle", "TreeCycle")

    def test_type_alias_resolution_error_rejects_non_bool_cycle_flag(self) -> None:
        invalid: Any = ["hunter2"]

        with pytest.raises(TypeError) as exc_info:
            TypeAliasResolutionError("bad alias", alias_chain=("Broken",), is_cycle=invalid)

        message = str(exc_info.value)
        assert "is_cycle" in message
        assert "list" in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")
