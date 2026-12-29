"""Tests for field options and the values they propagate into."""

from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    MultipleValidationErrors,
    ValidatorContext,
    field_validator,
)
from dotenvmodel.fields import FieldInfo
from dotenvmodel.types import SecretStr
from tests.conftest import assert_secret_absent_from_chain


class TestSecretStrInCollections:
    """Test that url_unquote works for SecretStr inside collections."""

    def test_url_unquote_in_list(self) -> None:
        class Config(DotEnvConfig):
            keys: list[SecretStr] = Field(default_factory=list)

        config = Config.load_from_dict({"KEYS": "key%2B1,key%2D2"})
        assert config.keys[0].get_secret_value() == "key+1"
        assert config.keys[1].get_secret_value() == "key-2"

    def test_url_unquote_in_dict_values(self) -> None:
        class Config(DotEnvConfig):
            secrets: dict[str, SecretStr] = Field(default_factory=dict)

        config = Config.load_from_dict({"SECRETS": "key=value%2B1"})
        assert config.secrets["key"].get_secret_value() == "value+1"

    def test_url_unquote_disabled_in_list(self) -> None:
        class Config(DotEnvConfig):
            keys: list[SecretStr] = Field(default_factory=list, url_unquote=False)

        config = Config.load_from_dict({"KEYS": "key%2B1"})
        assert config.keys[0].get_secret_value() == "key%2B1"

    def test_class_level_url_unquote_false_applies_to_list_elements(self) -> None:
        """The class setting reaches element coercion, not just the field wrapper."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False

            keys: list[SecretStr] = Field(default_factory=list)

        config = Config.load_from_dict({"KEYS": "key%2B1,key%2D2"})
        assert [key.get_secret_value() for key in config.keys] == ["key%2B1", "key%2D2"]

    def test_class_level_url_unquote_false_applies_to_dict_values(self) -> None:
        """Dict value coercion resolves the same effective setting."""

        class Config(DotEnvConfig):
            url_unquote_secrets = False

            secrets: dict[str, SecretStr] = Field(default_factory=dict)

        config = Config.load_from_dict({"SECRETS": "key=value%2B1"})
        assert config.secrets["key"].get_secret_value() == "value%2B1"


class TestPathInCollections:
    """Test that resolve_path works for Path inside collections."""

    def test_resolve_path_in_list(self) -> None:
        class Config(DotEnvConfig):
            paths: list[Path] = Field(default_factory=list)

        config = Config.load_from_dict({"PATHS": "~/logs,/var/log"})
        # resolve_path resolves each element, so compare against resolved paths:
        # on macOS /var is a symlink to /private/var.
        assert config.paths[0] == (Path.home() / "logs").resolve()
        assert config.paths[1] == Path("/var/log").resolve()

    def test_resolve_path_disabled_in_list(self) -> None:
        class Config(DotEnvConfig):
            paths: list[Path] = Field(default_factory=list, resolve_path=False)

        config = Config.load_from_dict({"PATHS": "~/logs"})
        assert config.paths[0] == Path("~/logs")


class TestListComplexTypes:
    """Test lists of complex types."""

    def test_list_uuid(self) -> None:
        from uuid import UUID

        class Config(DotEnvConfig):
            uuids: list[UUID] = Field(default_factory=list)

        config = Config.load_from_dict(
            {"UUIDS": "550e8400-e29b-41d4-a716-446655440000,660e8400-e29b-41d4-a716-446655440000"}
        )
        assert len(config.uuids) == 2
        assert config.uuids[0] == UUID("550e8400-e29b-41d4-a716-446655440000")

    def test_list_decimal(self) -> None:
        from decimal import Decimal

        class Config(DotEnvConfig):
            prices: list[Decimal] = Field(default_factory=list)

        config = Config.load_from_dict({"PRICES": "1.5,2.5,3.5"})
        assert config.prices == [Decimal("1.5"), Decimal("2.5"), Decimal("3.5")]

    def test_list_datetime(self) -> None:
        from datetime import datetime

        class Config(DotEnvConfig):
            times: list[datetime] = Field(default_factory=list)

        config = Config.load_from_dict({"TIMES": "2025-01-15T10:30:00,2025-06-01T08:00:00"})
        assert config.times[0] == datetime(2025, 1, 15, 10, 30, 0)  # noqa: DTZ001
        assert config.times[1] == datetime(2025, 6, 1, 8, 0, 0)  # noqa: DTZ001

    def test_list_timedelta(self) -> None:
        from datetime import timedelta

        class Config(DotEnvConfig):
            durations: list[timedelta] = Field(default_factory=list)

        config = Config.load_from_dict({"DURATIONS": "1h,30m,90s"})
        assert config.durations[0] == timedelta(hours=1)
        assert config.durations[1] == timedelta(minutes=30)
        assert config.durations[2] == timedelta(seconds=90)


class TestDictComplexTypes:
    """Test dicts with non-string types."""

    def test_dict_str_int(self) -> None:
        class Config(DotEnvConfig):
            ports: dict[str, int] = Field(default_factory=dict)

        config = Config.load_from_dict({"PORTS": "web=8080,api=3000"})
        assert config.ports == {"web": 8080, "api": 3000}

    def test_dict_empty_values(self) -> None:
        class Config(DotEnvConfig):
            headers: dict[str, str] = Field(default_factory=dict)

        config = Config.load_from_dict({"HEADERS": "X-Forwarded-For=,Content-Type=text/html"})
        assert config.headers == {"X-Forwarded-For": "", "Content-Type": "text/html"}


class TestMultipleValidationErrorsSecretMasking:
    """Test that SecretStr values are masked in aggregate error messages."""

    def test_multiple_errors_no_secret_leak(self) -> None:
        class Config(DotEnvConfig):
            key1: SecretStr = Field(min_length=32)
            key2: SecretStr = Field(min_length=32)

        with pytest.raises(MultipleValidationErrors) as exc_info:
            Config.load_from_dict({"KEY1": "first-short", "KEY2": "second-tiny"})

        error = exc_info.value
        assert len(error.errors) == 2
        first, second = error.errors
        assert isinstance(first, ConstraintViolationError)
        assert isinstance(second, ConstraintViolationError)
        assert (first.field_name, first.constraint) == ("key1", "min_length=32")
        assert (second.field_name, second.constraint) == ("key2", "min_length=32")
        assert_secret_absent_from_chain(error, "first-short", "second-tiny")
        assert str(error).count("**********") == 2


class TestFieldMetadata:
    """User metadata is a validated, read-only snapshot that never renders."""

    def test_absent_metadata_is_an_empty_read_only_mapping(self) -> None:
        field = Field()

        assert field.metadata == {}
        assert isinstance(field.metadata, MappingProxyType)
        with pytest.raises(TypeError):
            field.metadata["owner"] = "platform"  # type: ignore[index]

    def test_metadata_is_keyword_only(self) -> None:
        with pytest.raises(TypeError):
            Field(None, {"owner": "platform"})  # type: ignore[call-arg]  # ty: ignore[too-many-positional-arguments]
        with pytest.raises(TypeError):
            FieldInfo(None, {"owner": "platform"})  # type: ignore[call-arg]  # ty: ignore[too-many-positional-arguments]

    def test_non_dict_mapping_is_accepted_by_both_field_constructors(self) -> None:
        for constructor in (Field, FieldInfo):
            field = constructor(metadata=MappingProxyType({"owner": "platform"}))

            assert field.metadata == {"owner": "platform"}
            assert isinstance(field.metadata, MappingProxyType)

    def test_metadata_is_isolated_from_later_caller_mutation(self) -> None:
        source: dict[str, Any] = {"owner": "platform"}
        field = Field(metadata=source)

        source["owner"] = "changed"
        source["team"] = "core"

        assert field.metadata == {"owner": "platform"}
        with pytest.raises(TypeError):
            field.metadata["owner"] = "changed"

    def test_nested_metadata_containers_are_isolated_from_later_caller_mutation(self) -> None:
        owners = ["platform"]
        regions = ["us"]
        nested = {"regions": regions}
        source: dict[str, Any] = {"owners": owners, "nested": nested}
        field = Field(metadata=source)

        owners.append("changed")
        regions.append("eu")
        nested["regions"] = ["mutated"]
        source["added"] = True

        assert field.metadata == {"owners": ["platform"], "nested": {"regions": ["us"]}}

    def test_metadata_keeps_opaque_values_and_callables_by_reference(self) -> None:
        marker = object()

        def callback() -> str:
            return "ok"

        field = Field(metadata={"marker": marker, "nested": [marker], "callback": callback})

        assert field.metadata["marker"] is marker
        assert field.metadata["nested"][0] is marker
        assert field.metadata["callback"] is callback

    @pytest.mark.parametrize(
        "value",
        [[("owner", "platform")], "owner=platform", 3, {("owner", "platform")}],
        ids=["list", "str", "int", "set"],
    )
    def test_non_mapping_metadata_is_rejected(self, value: Any) -> None:
        with pytest.raises(TypeError, match="metadata must be a Mapping or None"):
            Field(metadata=value)

    def test_non_str_metadata_keys_are_rejected(self) -> None:
        metadata: Any = {1: "platform"}

        with pytest.raises(TypeError, match="metadata keys must be str, got int"):
            Field(metadata=metadata)

    def test_metadata_survives_inheritance_and_validator_wiring(self) -> None:
        class Base(DotEnvConfig):
            token: str = Field(default="x", metadata={"owner": "platform"})

        class Child(Base):
            @field_validator("token")
            def uppercase(self, value: str, ctx: ValidatorContext) -> str:
                return value.upper()

        assert Child.get_fields()["token"][1].metadata == {"owner": "platform"}
        assert Child.get_fields()["token"][1].metadata == Base.get_fields()["token"][1].metadata

    def test_metadata_survives_class_default_resolution(self) -> None:
        class Config(DotEnvConfig):
            url_unquote_secrets = False
            token: SecretStr = Field(metadata={"owner": "security"})

        inherited = Config.get_fields()["token"][1]
        resolved = inherited.with_class_defaults(
            url_unquote=True, interpolate=True, allow_non_finite=False
        )

        assert resolved.url_unquote is True
        assert resolved.metadata == {"owner": "security"}

    def test_class_default_resolution_preserves_the_legacy_call_signature(self) -> None:
        field = FieldInfo()

        resolved = field.with_class_defaults(url_unquote=True, interpolate=True)

        assert resolved.finite is False

    def test_redeclaring_a_field_replaces_rather_than_merges_metadata(self) -> None:
        class Base(DotEnvConfig):
            value: str = Field(default="x", metadata={"owner": "platform", "tier": "one"})

        class Redeclared(Base):
            value: str = Field(default="y")

        class Overridden(Base):
            value: str = Field(default="y", metadata={"tier": "two"})

        assert Redeclared.get_fields()["value"][1].metadata == {}
        assert Overridden.get_fields()["value"][1].metadata == {"tier": "two"}
        assert Base.get_fields()["value"][1].metadata == {"owner": "platform", "tier": "one"}

    def test_metadata_is_absent_from_field_info_repr(self) -> None:
        field = Field(default="hunter2", sensitive=True, metadata={"owner": "platform-team"})

        rendered = repr(field)

        assert "platform-team" not in rendered
        assert "metadata" not in rendered
        assert "default=<secret>" in rendered

    def test_metadata_is_absent_from_generated_documentation(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            port: int = Field(default=8000, metadata={"owner": "platform-team"})

        rendered = [
            Config.describe(output_format=output_format)
            for output_format in ("table", "markdown", "json", "html", "dotenv")
        ]
        rendered.append(Config.generate_env_example())

        assert all("platform-team" not in document for document in rendered)


class TestChoiceSnapshotIsolation:
    """Declared choices copy nested built-in containers and share opaque entries."""

    def test_nested_choice_containers_are_isolated_from_later_caller_mutation(self) -> None:
        first = {"name": "dev"}
        choices = [first, {"name": "prod"}]
        field = Field(choices=choices)

        first["name"] = "mutated"
        choices.append({"name": "injected"})

        assert field.choices == [{"name": "dev"}, {"name": "prod"}]

    def test_opaque_choice_entries_are_shared_by_reference(self) -> None:
        marker = object()

        field = Field(choices=[marker, "plain"])

        assert field.choices is not None
        assert field.choices[0] is marker


class TestAliasDeclarations:
    """`Field(alias=...)` accepts one absolute name or an ordered fallback list."""

    @pytest.mark.parametrize("constructor", [Field, FieldInfo], ids=["field", "field-info"])
    def test_ordered_sequence_is_snapshotted_in_priority_order(self, constructor) -> None:
        field = constructor(alias=["NEW_KEY", "OLD_KEY", "LEGACY_KEY"])

        assert field.alias == "NEW_KEY"
        assert field.aliases == ("NEW_KEY", "OLD_KEY", "LEGACY_KEY")
        assert field.fallback_aliases == ("OLD_KEY", "LEGACY_KEY")

    @pytest.mark.parametrize("spelling", [["A", "B"], ("A", "B")], ids=["list", "tuple"])
    def test_list_and_tuple_spellings_are_equivalent(self, spelling) -> None:
        field = Field(alias=spelling)

        assert field.alias == "A"
        assert field.aliases == ("A", "B")

    def test_single_string_alias_has_no_fallbacks(self) -> None:
        field = Field(alias="DATABASE_URL")

        assert field.alias == "DATABASE_URL"
        assert field.aliases == ("DATABASE_URL",)
        assert field.fallback_aliases == ()

    def test_absent_alias_has_no_aliases(self) -> None:
        field = Field()

        assert field.alias is None
        assert field.aliases == ()
        assert field.fallback_aliases == ()

    def test_legacy_empty_alias_is_preserved_as_no_alias(self) -> None:
        field = Field(alias="")

        assert field.alias == ""
        assert field.aliases == ()
        assert field.fallback_aliases == ()

    def test_snapshot_is_isolated_from_later_caller_mutation(self) -> None:
        aliases = ["NEW_KEY", "OLD_KEY"]
        field = Field(alias=aliases)

        aliases.append("INJECTED_KEY")

        assert field.aliases == ("NEW_KEY", "OLD_KEY")

    @pytest.mark.parametrize(
        ("alias", "error"),
        [
            (b"NEW_KEY", TypeError),
            (bytearray(b"NEW_KEY"), TypeError),
            ({"NEW_KEY", "OLD_KEY"}, TypeError),
            (frozenset({"NEW_KEY"}), TypeError),
            (42, TypeError),
            (["NEW_KEY", 7], TypeError),
            ([], ValueError),
            ((), ValueError),
            (["NEW_KEY", ""], ValueError),
            (["NEW_KEY", "   "], ValueError),
            (["NEW_KEY", "NEW_KEY"], ValueError),
        ],
        ids=[
            "bytes",
            "bytearray",
            "set",
            "frozenset",
            "int",
            "non-str-entry",
            "empty-list",
            "empty-tuple",
            "blank-entry",
            "whitespace-entry",
            "duplicate",
        ],
    )
    def test_invalid_aliases_are_rejected_at_declaration(
        self, alias: Any, error: type[Exception]
    ) -> None:
        with pytest.raises(error):
            Field(alias=alias)
        with pytest.raises(error):
            FieldInfo(alias=alias)

    def test_repr_names_only_the_fallback_aliases(self) -> None:
        field = Field(alias=["NEW_KEY", "OLD_KEY"])

        rendered = repr(field)

        assert "alias='NEW_KEY'" in rendered
        assert "fallback_aliases=('OLD_KEY',)" in rendered

    def test_equality_distinguishes_fallback_aliases(self) -> None:
        assert Field(alias=["A", "B"]) == Field(alias=["A", "B"])
        assert Field(alias=["A", "B"]) != Field(alias=["A"])
        assert Field(alias=["A", "B"]) != Field(alias="A")


class TestFieldExampleOption:
    """`Field(example=...)` is a validated, public placeholder declaration."""

    def test_defaults_to_none_on_both_constructors(self) -> None:
        assert Field().example is None
        assert FieldInfo().example is None

    def test_empty_string_is_a_valid_example(self) -> None:
        assert Field(example="").example == ""
        assert FieldInfo(example="").example == ""

    def test_example_is_keyword_only(self) -> None:
        with pytest.raises(TypeError):
            Field(None, "placeholder")  # type: ignore[call-arg]  # ty: ignore[too-many-positional-arguments]
        with pytest.raises(TypeError):
            FieldInfo(None, "placeholder")  # type: ignore[call-arg]  # ty: ignore[too-many-positional-arguments]

    @pytest.mark.parametrize(
        "value",
        [0, 1.5, True, b"placeholder", ["placeholder"], {"placeholder": "value"}],
        ids=["int", "float", "bool", "bytes", "list", "dict"],
    )
    def test_rejects_non_str_example(self, value: Any) -> None:
        with pytest.raises(TypeError, match="example must be str or None"):
            Field(example=value)

    @pytest.mark.parametrize(
        "character",
        ["\x00", "\n", "\r", "\t", "\x1f", "\x7f", "\x85", "\x9f", "\u2028", "\u2029"],
        ids=[
            "nul",
            "line-feed",
            "carriage-return",
            "tab",
            "unit-separator",
            "delete",
            "next-line",
            "c1-max",
            "line-separator",
            "paragraph-separator",
        ],
    )
    def test_rejects_control_characters_and_unicode_line_separators(self, character: str) -> None:
        with pytest.raises(ValueError, match="example must not contain"):
            Field(example=f"https://example.com{character}APP_KEY=leaked")

    def test_rejection_message_never_echoes_the_rejected_value(self) -> None:
        rejected = "https://example.com\nAPP_KEY=leaked"

        with pytest.raises(ValueError) as excinfo:
            Field(example=rejected)

        message = str(excinfo.value)
        assert "APP_KEY" not in message
        assert "https://example.com" not in message
        assert "\n" not in message

    @pytest.mark.parametrize(
        "example",
        [
            "https://api.example.com/v1?region=eu&tier=gold",
            "sk-your-key-here",
            "naïve placeholder",
            "two  spaces",
            "quote \" and ' apostrophe",
            "${TOKEN}",
            "-",
        ],
        ids=["url", "token", "unicode", "spaces", "quotes", "interpolation-syntax", "dash"],
    )
    def test_accepts_public_placeholder_text_verbatim(self, example: str) -> None:
        assert Field(example=example).example == example

    def test_example_survives_inheritance_and_class_default_resolution(self) -> None:
        class Base(DotEnvConfig):
            url_unquote_secrets = False
            token: SecretStr = Field(example="sk-placeholder")

        class Child(Base):
            @field_validator("token")
            def normalize(self, value: SecretStr, ctx: ValidatorContext) -> SecretStr:
                return value

        inherited = Child.get_fields()["token"][1]
        resolved = inherited.with_class_defaults(
            url_unquote=True, interpolate=True, always_copy=True
        )

        assert inherited is not Base.get_fields()["token"][1]
        assert inherited.example == "sk-placeholder"
        assert resolved is not inherited
        assert resolved.example == "sk-placeholder"

    def test_redeclaring_a_field_resets_the_example(self) -> None:
        class Base(DotEnvConfig):
            token: str = Field(default="x", example="placeholder")

        class Redeclared(Base):
            token: str = Field(default="x")

        assert Redeclared.get_fields()["token"][1].example is None

    def test_example_participates_in_equality(self) -> None:
        assert Field(example="a") == Field(example="a")
        assert Field(example="a") != Field(example="b")
        assert Field() != Field(example="")

    def test_repr_shows_a_declared_example(self) -> None:
        assert "example='placeholder'" in repr(Field(example="placeholder"))
        assert "example=''" in repr(Field(example=""))
        assert "example" not in repr(Field())


class TestDefaultFactoryDeclarations:
    """`default_factory` is validated at declaration and conflicts with any default."""

    @pytest.mark.parametrize("constructor", [Field, FieldInfo], ids=["field", "field-info"])
    def test_explicit_required_ellipsis_conflicts_with_a_factory(self, constructor) -> None:
        with pytest.raises(ValueError, match="Cannot specify both 'default' and 'default_factory'"):
            constructor(..., default_factory=list)

    @pytest.mark.parametrize("constructor", [Field, FieldInfo], ids=["field", "field-info"])
    @pytest.mark.parametrize(
        "factory",
        [42, "not-a-callable", [], {"name": "value"}],
        ids=["int", "str", "list", "dict"],
    )
    def test_non_callable_factory_is_rejected_at_declaration(
        self, constructor, factory: Any
    ) -> None:
        with pytest.raises(TypeError) as exc_info:
            constructor(default_factory=factory)

        message = str(exc_info.value)
        assert "default_factory must be callable" in message
        assert type(factory).__name__ in message

    @pytest.mark.parametrize("constructor", [Field, FieldInfo], ids=["field", "field-info"])
    def test_factory_rejection_never_echoes_the_rejected_value(self, constructor) -> None:
        with pytest.raises(TypeError) as exc_info:
            constructor(default_factory="hunter2-factory")

        assert_secret_absent_from_chain(exc_info.value, "hunter2-factory")

    def test_valid_required_and_factory_declarations_keep_their_requiredness(self) -> None:
        assert Field(...).required is True
        assert Field().required is True
        assert Field(default_factory=list).required is False


class TestSeparatorDeclarations:
    """The collection delimiter is validated as a non-empty string at declaration."""

    @pytest.mark.parametrize("constructor", [Field, FieldInfo], ids=["field", "field-info"])
    @pytest.mark.parametrize(
        "separator",
        [5, None, b",", [","], True],
        ids=["int", "none", "bytes", "list", "bool"],
    )
    def test_non_str_separator_is_rejected_at_declaration(
        self, constructor, separator: Any
    ) -> None:
        with pytest.raises(TypeError) as exc_info:
            constructor(separator=separator)

        message = str(exc_info.value)
        assert "separator must be str" in message
        assert type(separator).__name__ in message

    @pytest.mark.parametrize("constructor", [Field, FieldInfo], ids=["field", "field-info"])
    def test_empty_separator_is_rejected_at_declaration(self, constructor) -> None:
        with pytest.raises(ValueError, match="separator must be a non-empty string"):
            constructor(separator="")

    @pytest.mark.parametrize("constructor", [Field, FieldInfo], ids=["field", "field-info"])
    @pytest.mark.parametrize(
        "separator", [";", "::", "||"], ids=["semicolon", "double-colon", "pipes"]
    )
    def test_valid_separators_are_preserved(self, constructor, separator: str) -> None:
        assert constructor(separator=separator).separator == separator

    @pytest.mark.parametrize("separator", ["::", "||"], ids=["double-colon", "pipes"])
    def test_multi_character_separators_load_collections(self, separator: str) -> None:
        class Config(DotEnvConfig):
            hosts: list[str] = Field(separator=separator)
            ports: dict[str, int] = Field(separator=separator)

        config = Config.load_from_dict(
            {
                "HOSTS": f"alpha{separator}beta",
                "PORTS": f"web=8080{separator}api=3000",
            }
        )

        assert config.hosts == ["alpha", "beta"]
        assert config.ports == {"web": 8080, "api": 3000}


class TestPathOptionMetadata:
    """`FieldInfo` equality and `repr()` cover the Path options."""

    def test_equality_distinguishes_the_path_options(self) -> None:
        assert Field(require_file=True) == Field(require_file=True)
        assert Field(require_file=True) != Field()
        assert Field(require_dir=True) == Field(require_dir=True)
        assert Field(require_dir=True) != Field()
        assert Field(resolve_path=False) != Field()
        assert Field(require_exists=True) != Field()
        assert Field(require_file=True) != Field(require_dir=True)
        assert Field(resolve_relative_to="env_dir") == Field(resolve_relative_to="env_dir")
        assert Field(resolve_relative_to="env_dir") != Field()

    def test_repr_names_the_env_dir_anchor(self) -> None:
        assert "resolve_relative_to='env_dir'" in repr(Field(resolve_relative_to="env_dir"))

    def test_repr_lists_every_non_default_path_option(self) -> None:
        rendered = repr(Field(resolve_path=False, require_exists=True))

        assert "resolve_path=False" in rendered
        assert "require_exists=True" in rendered
        assert "require_file" not in rendered
        assert "require_dir" not in rendered

    def test_repr_lists_a_kind_requirement(self) -> None:
        assert "require_file=True" in repr(Field(require_file=True))
        assert "require_dir=True" in repr(Field(require_dir=True))

    def test_repr_omits_default_path_options(self) -> None:
        rendered = repr(Field())

        assert "resolve_path" not in rendered
        assert "require_exists" not in rendered
        assert "require_file" not in rendered
        assert "require_dir" not in rendered
        assert "resolve_relative_to" not in rendered


class TestClassDefaultResolutionSnapshot:
    """`always_copy=True` returns an isolated snapshot of the declarative containers."""

    def test_with_class_defaults_always_copy_snapshots_declarative_containers(self) -> None:
        field = FieldInfo(
            default={"hosts": ["a"]},
            choices=[{"name": "dev"}],
            metadata={"tags": ["one"]},
        )

        resolved = field.with_class_defaults(
            url_unquote=True,
            interpolate=True,
            allow_non_finite=True,
            always_copy=True,
        )

        assert resolved is not field
        assert resolved.choices is not None
        resolved.default["hosts"].append("mutated")
        resolved.choices[0]["name"] = "mutated"
        resolved.metadata["tags"].append("mutated")
        assert field.default == {"hosts": ["a"]}
        assert field.choices == [{"name": "dev"}]
        assert field.metadata == {"tags": ["one"]}


class TestClassDefaultOptionValidation:
    """Class-default resolution rejects non-bool options instead of storing their truthiness."""

    @pytest.mark.parametrize(
        "option_name",
        ["url_unquote", "interpolate", "allow_non_finite", "inherited_sensitive", "always_copy"],
    )
    def test_rejects_non_bool_options(self, option_name: str) -> None:
        options: dict[str, Any] = {"url_unquote": True, "interpolate": True}
        options[option_name] = ["hunter2"]

        with pytest.raises(TypeError) as exc_info:
            FieldInfo().with_class_defaults(**options)

        message = str(exc_info.value)
        assert option_name in message
        assert "list" in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")
