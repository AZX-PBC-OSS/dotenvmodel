from __future__ import annotations

import types
import typing
import typing as t
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, ClassVar, Final, ForwardRef
from uuid import UUID

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    MissingFieldError,
    Required,
    ValidationError,
    ValidatorContext,
    field_validator,
)
from dotenvmodel.types import SecretStr
from tests.conftest import assert_secret_absent_from_chain

if TYPE_CHECKING:
    import typing as typing_only

    from dotenvmodel.types import PostgresDsn as TypeCheckingOnlyDsn

    class MissingType:
        """Visible to type checkers only, so runtime resolution must fail."""

    class TypeCheckingOnlyType:
        """Visible to type checkers only; a ClassVar inner type is never resolved."""


class TestFutureAnnotations:
    """Test that dotenvmodel works with `from __future__ import annotations` (PEP 563)."""

    def test_basic_types_with_future_annotations(self) -> None:
        class Config(DotEnvConfig):
            name: str = Field(default="test")
            port: int = Field(default=8000)
            debug: bool = Field(default=False)
            timeout: float = Field(default=30.0)

        config = Config.load_from_dict({"name": "app", "port": "9000", "debug": "true"})
        assert config.name == "app"
        assert config.port == 9000
        assert config.debug is True
        assert config.timeout == 30.0

    def test_required_field_with_future_annotations(self) -> None:
        class Config(DotEnvConfig):
            api_key: str = Field()

        config = Config.load_from_dict({"API_KEY": "secret123"})
        assert config.api_key == "secret123"

    def test_optional_types_with_future_annotations(self) -> None:
        class Config(DotEnvConfig):
            optional_value: str | None = Field()
            optional_port: int | None = Field()

        config = Config.load_from_dict({})
        assert config.optional_value is None
        assert config.optional_port is None

        config2 = Config.load_from_dict({"OPTIONAL_VALUE": "hello", "OPTIONAL_PORT": "8080"})
        assert config2.optional_value == "hello"
        assert config2.optional_port == 8080

    @pytest.mark.parametrize(
        "build_marker",
        [
            pytest.param(lambda: Field(...), id="field-ellipsis"),
            pytest.param(lambda: Required, id="required-sentinel"),
            pytest.param(lambda: ..., id="bare-ellipsis"),
        ],
    )
    def test_explicit_required_optional_fields_with_future_annotations(
        self, build_marker: typing.Callable[[], typing.Any]
    ) -> None:
        """Explicit required markers survive PEP 563 forward-ref hint resolution."""

        class SubSection(DotEnvConfig):
            host: str = Field(default="localhost")

        class OptSection(DotEnvConfig):
            env_prefix = "OPT_"
            host: str = Field(default="opt-host")

        class Config(DotEnvConfig):
            port: int | None = build_marker()
            legacy_port: typing.Optional[int] = build_marker()  # noqa: UP045  # Explicitly testing legacy Optional spelling.
            section: SubSection | None = build_marker()
            defaulted: int | None = Field()
            defaulted_section: OptSection | None = Field()

        fields = Config.get_fields()
        assert fields["port"][1].required is True
        assert fields["legacy_port"][1].required is True
        assert fields["section"][1].required is True
        assert fields["defaulted"][1].required is False
        assert fields["defaulted_section"][1].required is False

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"LEGACY_PORT": "2", "HOST": "db"})
        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"PORT": "1", "HOST": "db"})
        with pytest.raises(MissingFieldError):
            Config.load_from_dict({"PORT": "1", "LEGACY_PORT": "2"})

        loaded = Config.load_from_dict({"PORT": "1", "LEGACY_PORT": "2", "HOST": "db"})
        assert loaded.port == 1
        assert loaded.legacy_port == 2
        assert loaded.section is not None
        assert loaded.section.host == "db"
        assert loaded.defaulted is None
        assert loaded.defaulted_section is None

    def test_collection_types_with_future_annotations(self) -> None:
        class Config(DotEnvConfig):
            hosts: list[str] = Field(default_factory=list)
            ports: list[int] = Field(default_factory=list)

        config = Config.load_from_dict({"HOSTS": "a,b,c", "PORTS": "1,2,3"})
        assert config.hosts == ["a", "b", "c"]
        assert config.ports == [1, 2, 3]

    def test_advanced_types_with_future_annotations(self) -> None:
        class Config(DotEnvConfig):
            uid: UUID = Field()
            price: Decimal = Field()
            created: datetime = Field()
            ttl: timedelta = Field()
            path: Path = Field(default=Path("/tmp"))
            secret: SecretStr = Field()

        config = Config.load_from_dict(
            {
                "UID": "550e8400-e29b-41d4-a716-446655440000",
                "PRICE": "19.99",
                "CREATED": "2025-01-15T10:30:00",
                "TTL": "1h30m",
                "SECRET": "my-secret",
            }
        )
        assert config.uid == UUID("550e8400-e29b-41d4-a716-446655440000")
        assert config.price == Decimal("19.99")
        assert config.created == datetime(2025, 1, 15, 10, 30, 0)  # noqa: DTZ001
        assert config.ttl == timedelta(hours=1, minutes=30)
        assert config.path == Path("/tmp").resolve()
        assert config.secret.get_secret_value() == "my-secret"

    def test_validation_with_future_annotations(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000, ge=1, le=65535)
            name: str = Field(min_length=3)

        config = Config.load_from_dict({"PORT": "3000", "NAME": "hello"})
        assert config.port == 3000
        assert config.name == "hello"

    def test_env_prefix_with_future_annotations(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            host: str = Field()
            port: int = Field(default=8000)

        config = Config.load_from_dict({"APP_HOST": "localhost", "APP_PORT": "9000"})
        assert config.host == "localhost"
        assert config.port == 9000

    def test_alias_with_future_annotations(self) -> None:
        class Config(DotEnvConfig):
            db_url: str = Field(alias="DATABASE_URL")

        config = Config.load_from_dict({"DATABASE_URL": "postgresql://localhost/db"})
        assert config.db_url == "postgresql://localhost/db"

    def test_inheritance_with_future_annotations(self) -> None:
        class BaseConfig(DotEnvConfig):
            debug: bool = Field(default=False)

        class ChildConfig(BaseConfig):
            port: int = Field(default=8000)

        config = ChildConfig.load_from_dict({"DEBUG": "true", "PORT": "9000"})
        assert config.debug is True
        assert config.port == 9000

    def test_describe_with_future_annotations(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000, ge=1, le=65535, description="Server port")
            debug: bool = Field(default=False, description="Debug mode")

        table = Config.describe()
        assert "PORT" in table
        assert "int" in table
        assert "DEBUG" in table
        assert "bool" in table

    def test_reload_with_future_annotations(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        monkeypatch.setenv("PORT", "9000")
        config = Config.load()
        assert config.port == 9000

        monkeypatch.setenv("PORT", "7000")
        config.reload()
        assert config.port == 7000


CV = ClassVar


class TestStringClassVarAnnotations:
    """PEP 563 turns every `ClassVar` spelling into text the metaclass must read."""

    def test_bare_classvar(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: ClassVar = "class-state"

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == "class-state"

    def test_subscripted_classvar(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: ClassVar[int] = 5

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == 5

    def test_typing_qualified_classvar(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: typing.ClassVar[int] = 5

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == 5

    def test_module_qualified_classvar(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: t.ClassVar[int] = 5

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == 5

    def test_runtime_alias_classvar(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: CV[int] = 5

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == 5

    def test_annotated_classvar(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: Annotated[ClassVar[int], "metadata"] = 5

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == 5

    def test_final_wrapped_classvar(self) -> None:
        class Config(DotEnvConfig):
            # The metaclass must tolerate this nesting; typing itself treats it
            # as redundant, so the type checkers object to the spelling.
            CONSTANT: Final[ClassVar[int]] = 5  # type: ignore[reportInvalidTypeForm]  # ty: ignore[redundant-final-classvar]

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == 5

    def test_classvar_of_final(self) -> None:
        class Config(DotEnvConfig):
            # The metaclass must tolerate this nesting; typing itself treats it
            # as redundant, so the type checkers object to the spelling.
            CONSTANT: ClassVar[Final[int]] = 5  # type: ignore[reportInvalidTypeForm]  # ty: ignore[redundant-final-classvar]

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == 5

    def test_classvar_with_type_checking_only_inner_type(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: ClassVar[TypeCheckingOnlyType]

        assert "CONSTANT" not in Config.get_fields()

    def test_classvar_imported_only_for_type_checking(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: typing_only.ClassVar[int] = 5

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == 5

    def test_annotated_string_classvar(self) -> None:
        class Config(DotEnvConfig):
            # The quoted inner annotation is the input under test.
            CONSTANT: Annotated["ClassVar[int]", "metadata"] = 5  # noqa: UP037

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == 5

    def test_double_quoted_classvar(self) -> None:
        class Config(DotEnvConfig):
            # The quoted spelling is the input under test; ruff would rather
            # the quotes were removed under PEP 563.
            CONSTANT: "ClassVar[int]" = 5  # noqa: UP037

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == 5

    def test_user_defined_classvar_class_is_a_field_type(self) -> None:
        class Config(DotEnvConfig):
            class ClassVar:  # deliberately shadows typing.ClassVar
                marker = "user"

            value: ClassVar = Field(default="loaded")

        assert "value" in Config.get_fields()
        assert Config.ClassVar.marker == "user"

    def test_shadowed_qualified_name_is_a_field_type(self) -> None:
        class TypingShim:
            ClassVar = int

        class Config(DotEnvConfig):
            value: TypingShim.ClassVar = Field(default=1)

        assert "value" in Config.get_fields()
        assert Config.load_from_dict({}).value == 1

    def test_class_body_type_shadows_enclosing_classvar_alias(self) -> None:
        CV = ClassVar  # noqa: N806, F841  # PEP 563 reads this runtime local.

        class Config(DotEnvConfig):
            class CV:
                marker = "class-body"

            value: CV = Field(default=CV())

        assert Config.get_fields()["value"][0] is Config.CV
        assert isinstance(Config.load_from_dict({}).value, Config.CV)


class TestLocalAndNestedAnnotationResolution:
    """Forward-reference annotations resolve against their real defining scope."""

    def test_local_nested_config_and_enum_resolve(self) -> None:
        class Color(Enum):
            RED = "red"

        class Section(DotEnvConfig):
            port: int = Field(default=1)

        class Config(DotEnvConfig):
            color: Color = Field(default=Color.RED)
            section: Section = Field(default_factory=Section)

        fields = Config.get_fields()
        assert fields["color"][0] is Color
        assert fields["section"][0] is Section

        config = Config.load_from_dict({})
        assert config.color is Color.RED
        assert config.section.port == 1

    def test_class_body_enum_resolves(self) -> None:
        class Config(DotEnvConfig):
            class Level(Enum):
                LOW = "low"

            level: Level = Field(default=Level.LOW)

        assert Config.get_fields()["level"][0] is Config.Level
        assert Config.load_from_dict({}).level is Config.Level.LOW

    def test_builtin_named_field_resolves_and_infers_optional(self) -> None:
        class Config(DotEnvConfig):
            int: int = Field(default=1)
            maybe: int | None = Field()

        fields = Config.get_fields()
        assert fields["int"][0] is int
        assert fields["maybe"][0] == (int | None)

        config = Config.load_from_dict({"INT": "5"})
        assert config.int == 5
        assert config.maybe is None

    def test_private_and_classvar_annotations_are_not_resolved(self) -> None:
        class Config(DotEnvConfig):
            _private: MissingType
            CV: ClassVar[MissingType]
            value: int = Field(default=1)

        assert list(Config.get_fields()) == ["value"]


class TestUnresolvableFieldAnnotations:
    """A field whose type is unavailable at runtime fails class creation."""

    def test_missing_local_type_fails_with_field_context(self) -> None:
        with pytest.raises(TypeError, match=r"Config\.value") as exc_info:

            class Config(DotEnvConfig):
                value: MissingType = Field(default=1)

        assert "MissingType" in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, NameError)

    def test_missing_type_inside_generic_fails(self) -> None:
        with pytest.raises(TypeError, match=r"Config\.values") as exc_info:

            class Config(DotEnvConfig):
                values: list[MissingType] = Field(default_factory=list)

        assert isinstance(exc_info.value.__cause__, NameError)

    def test_missing_callable_parameter_type_fails(self) -> None:
        callable_forward_ref: object = typing.Callable[[ForwardRef("MissingType")], int]  # ty: ignore[invalid-type-form]  # Deliberate runtime forward-ref shape.
        with pytest.raises(TypeError, match=r"Config\.callback") as exc_info:
            type(
                "Config",
                (DotEnvConfig,),
                {
                    "__module__": __name__,
                    "__annotations__": {"callback": callable_forward_ref},
                    "callback": Field(default=None),
                },
            )

        assert isinstance(exc_info.value.__cause__, NameError)

    def test_type_checking_only_import_fails(self) -> None:
        with pytest.raises(TypeError, match=r"Config\.dsn") as exc_info:

            class Config(DotEnvConfig):
                dsn: TypeCheckingOnlyDsn = Field()

        assert isinstance(exc_info.value.__cause__, NameError)

    def test_nested_forward_reference_inside_generic_fails(self) -> None:
        """The `list[ForwardRef(...)]` shape Python 3.14+ reports must fail too."""
        generic_forward_ref: object = types.GenericAlias(list, ForwardRef("MissingType"))
        with pytest.raises(TypeError, match=r"Config\.values") as exc_info:
            type(
                "Config",
                (DotEnvConfig,),
                {
                    "__module__": __name__,
                    "__annotations__": {"values": generic_forward_ref},
                    "values": Field(default_factory=list),
                },
            )

        assert isinstance(exc_info.value.__cause__, NameError)

    def test_malformed_string_annotation_fails_with_field_context(self) -> None:
        """A malformed string annotation is a field, not class state, and fails clearly."""
        with pytest.raises(TypeError, match=r"Config\.value") as exc_info:
            type(
                "Config",
                (DotEnvConfig,),
                {
                    "__module__": __name__,
                    "__annotations__": {"value": "ClassVar["},
                    "value": Field(default=1),
                },
            )

        message = str(exc_info.value)
        assert "cannot resolve annotation 'ClassVar['" in message
        assert isinstance(exc_info.value.__cause__, SyntaxError)

    def test_missing_attribute_on_shadowed_qualifier_is_not_classvar(self) -> None:
        """A qualified name that exists but has no `ClassVar` attribute is a field."""

        class TypingShim:
            pass

        with pytest.raises(TypeError, match=r"Config\.value") as exc_info:
            type(
                "Config",
                (DotEnvConfig,),
                {
                    "__module__": __name__,
                    "__annotations__": {"value": "TypingShim.ClassVar"},
                    "TypingShim": TypingShim,
                    "value": 5,
                },
            )

        assert isinstance(exc_info.value.__cause__, AttributeError)


REVOKED_TOKEN = "hunter2-revoked-token"


class TestSensitiveCollectionLifecycle:
    """A PEP 563 config exercising every sensitive-collection behaviour at once.

    Combines stringified annotations with a `ClassVar` whose inner type is
    only visible to type checkers, a sensitive `list[SecretStr]` field under
    a collection constraint and a decorator hook, custom instance state
    produced by `post_load()`, and the staged exception-atomic `reload()`.
    """

    def test_load_redact_and_reload_lifecycle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Config(DotEnvConfig):
            VERSION: ClassVar[str] = "2.1"
            # The inner type exists for type checkers only, so the metaclass
            # must skip this ClassVar before ever resolving its annotation.
            PROTOCOL: ClassVar[TypeCheckingOnlyType]

            app_name: str = Field(default="svc")
            tokens: list[SecretStr] = Field(min_items=1, max_items=4)

            @field_validator("tokens")
            def reject_revoked(
                self, value: list[SecretStr], ctx: ValidatorContext
            ) -> list[SecretStr]:
                for token in value:
                    if token.get_secret_value() == REVOKED_TOKEN:
                        # Deliberately leak the plaintext into the hook error;
                        # the raised violation must not carry it onward.
                        raise ValueError(f"token revoked: {token.get_secret_value()}")
                return value

            def post_load(self) -> list[ValidationError] | None:
                self.token_count = len(self.tokens)
                return None

        # ClassVar is preserved on the class and excluded from the registry.
        assert Config.VERSION == "2.1"
        assert not hasattr(Config, "PROTOCOL")
        assert set(Config.get_fields()) == {"app_name", "tokens"}

        monkeypatch.setenv("APP_NAME", "gateway")
        monkeypatch.setenv("TOKENS", "alpha-secret,beta-secret")
        config = Config.load()

        assert config.app_name == "gateway"
        assert [t.get_secret_value() for t in config.tokens] == ["alpha-secret", "beta-secret"]
        assert config.token_count == 2

        # repr() masks the sensitive collection wholesale and never shows
        # ClassVar state; describe() documents only real fields.
        rendered = repr(config)
        assert "tokens='**********'" in rendered
        assert "alpha-secret" not in rendered
        assert "VERSION" not in rendered

        table = Config.describe()
        assert "TOKENS" in table and "APP_NAME" in table
        assert "VERSION" not in table and "PROTOCOL" not in table

        # A reload failing on the sensitive collection is exception-atomic:
        # the hook's plaintext never reaches the raised error or its chain,
        # and every prior binding survives untouched.
        before = dict(vars(config))
        params_before = config.loaded_with()
        monkeypatch.setenv("TOKENS", f"alpha-secret,{REVOKED_TOKEN}")

        with pytest.raises(ConstraintViolationError) as exc_info:
            config.reload()

        assert_secret_absent_from_chain(exc_info.value, REVOKED_TOKEN)
        assert exc_info.value.value == "**********"
        assert vars(config) == before
        assert config.loaded_with() is params_before
        assert Config.VERSION == "2.1"

        # A subsequent valid reload commits onto the same instance.
        monkeypatch.setenv("TOKENS", "gamma-secret")
        assert config.reload() is config
        assert [t.get_secret_value() for t in config.tokens] == ["gamma-secret"]
        assert config.app_name == "gateway"
        assert config.token_count == 1
        assert Config.VERSION == "2.1"
