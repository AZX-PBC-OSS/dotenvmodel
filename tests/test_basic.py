"""Basic tests for dotenvmodel."""

import math
import subprocess
import sys
import typing
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, ClassVar, Final, ForwardRef, Literal

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    MissingFieldError,
    Required,
    TypeCoercionError,
    UnknownFieldError,
)
from tests.conftest import assert_secret_absent_from_chain

type LogLevelSetting = Literal["DEBUG", "INFO"]


class TestBasicTypes:
    """Test basic type coercion."""

    def test_string_field(self) -> None:
        """Test string field coercion."""

        class Config(DotEnvConfig):
            name: str = Field()

        config = Config.load_from_dict({"NAME": "test"})
        assert config.name == "test"

    def test_int_field(self) -> None:
        """Test integer field coercion."""

        class Config(DotEnvConfig):
            port: int = Field()

        config = Config.load_from_dict({"PORT": "8000"})
        assert config.port == 8000
        assert isinstance(config.port, int)

    def test_float_field(self) -> None:
        """Test float field coercion."""

        class Config(DotEnvConfig):
            timeout: float = Field()

        config = Config.load_from_dict({"TIMEOUT": "30.5"})
        assert config.timeout == 30.5
        assert isinstance(config.timeout, float)

    def test_bool_field_true(self) -> None:
        """Test boolean field coercion for true values."""

        class Config(DotEnvConfig):
            debug: bool = Field()

        for value in ["true", "True", "TRUE", "1", "yes", "YES", "on", "ON", "t", "y"]:
            config = Config.load_from_dict({"DEBUG": value})
            assert config.debug is True

    def test_bool_field_false(self) -> None:
        """Test boolean field coercion for false values."""

        class Config(DotEnvConfig):
            debug: bool = Field()

        for value in ["false", "False", "FALSE", "0", "no", "NO", "off", "OFF", "f", "n"]:
            config = Config.load_from_dict({"DEBUG": value})
            assert config.debug is False

    def test_bool_field_invalid(self) -> None:
        """Test boolean field coercion for invalid values."""

        class Config(DotEnvConfig):
            debug: bool = Field()

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"DEBUG": "maybe"})


class TestCollectionTypes:
    """Test collection type coercion."""

    def test_list_str(self) -> None:
        """Test list[str] coercion."""

        class Config(DotEnvConfig):
            hosts: list[str] = Field()

        config = Config.load_from_dict({"HOSTS": "localhost,example.com,*.example.com"})
        assert config.hosts == ["localhost", "example.com", "*.example.com"]

    def test_list_int(self) -> None:
        """Test list[int] coercion."""

        class Config(DotEnvConfig):
            ports: list[int] = Field()

        config = Config.load_from_dict({"PORTS": "8000,8001,8002"})
        assert config.ports == [8000, 8001, 8002]

    def test_list_with_custom_separator(self) -> None:
        """Test list with custom separator."""

        class Config(DotEnvConfig):
            tags: list[str] = Field(separator=";")

        config = Config.load_from_dict({"TAGS": "web;api;backend"})
        assert config.tags == ["web", "api", "backend"]

    def test_set_str(self) -> None:
        """Test set[str] coercion."""

        class Config(DotEnvConfig):
            roles: set[str] = Field()

        config = Config.load_from_dict({"ROLES": "admin,user,admin"})
        assert config.roles == {"admin", "user"}

    def test_tuple_str(self) -> None:
        """Test tuple[str, ...] coercion."""

        class Config(DotEnvConfig):
            coordinates: tuple[str, ...] = Field()

        config = Config.load_from_dict({"COORDINATES": "x,y,z"})
        assert config.coordinates == ("x", "y", "z")

    def test_dict_str_str(self) -> None:
        """Test dict[str, str] coercion."""

        class Config(DotEnvConfig):
            headers: dict[str, str] = Field()

        config = Config.load_from_dict({"HEADERS": "Content-Type=application/json,Accept=*/*"})
        assert config.headers == {"Content-Type": "application/json", "Accept": "*/*"}


class TestRequiredFields:
    """Test required field validation."""

    def test_required_with_sentinel(self) -> None:
        """Test required field using Required sentinel."""

        class Config(DotEnvConfig):
            api_key: str = Required

        with pytest.raises(MissingFieldError) as exc_info:
            Config.load_from_dict({})

        assert "api_key" in str(exc_info.value)
        assert "API_KEY" in str(exc_info.value)

    def test_required_with_field(self) -> None:
        """Test required field using Field() with no default."""

        class Config(DotEnvConfig):
            database_url: str = Field()

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({})

    def test_required_with_ellipsis(self) -> None:
        """Test required field using ellipsis."""

        class Config(DotEnvConfig):
            secret: str = ...  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

        with pytest.raises(MissingFieldError):
            Config.load_from_dict({})


class TestDefaultValues:
    """Test default value handling."""

    def test_simple_default(self) -> None:
        """Test simple default value."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        config = Config.load_from_dict({})
        assert config.port == 8000

    def test_default_factory(self) -> None:
        """Test default_factory for mutable defaults."""

        class Config(DotEnvConfig):
            hosts: list[str] = Field(default_factory=list)

        config = Config.load_from_dict({})
        assert config.hosts == []
        assert isinstance(config.hosts, list)

    def test_override_default(self) -> None:
        """Test overriding default value."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        config = Config.load_from_dict({"PORT": "3000"})
        assert config.port == 3000


class TestValidation:
    """Test field validation."""

    def test_numeric_ge(self) -> None:
        """Test greater than or equal validation."""

        class Config(DotEnvConfig):
            port: int = Field(ge=1)

        # Valid
        config = Config.load_from_dict({"PORT": "1"})
        assert config.port == 1

        # Invalid
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"PORT": "0"})

    def test_numeric_le(self) -> None:
        """Test less than or equal validation."""

        class Config(DotEnvConfig):
            port: int = Field(le=65535)

        # Valid
        config = Config.load_from_dict({"PORT": "65535"})
        assert config.port == 65535

        # Invalid
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"PORT": "65536"})

    def test_numeric_gt(self) -> None:
        """Test greater than validation."""

        class Config(DotEnvConfig):
            timeout: float = Field(gt=0)

        # Valid
        config = Config.load_from_dict({"TIMEOUT": "0.1"})
        assert config.timeout == 0.1

        # Invalid
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"TIMEOUT": "0"})

    def test_numeric_lt(self) -> None:
        """Test less than validation."""

        class Config(DotEnvConfig):
            timeout: float = Field(lt=3600)

        # Valid
        config = Config.load_from_dict({"TIMEOUT": "3599.9"})
        assert config.timeout == 3599.9

        # Invalid
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"TIMEOUT": "3600"})

    def test_string_min_length(self) -> None:
        """Test string minimum length validation."""

        class Config(DotEnvConfig):
            api_key: str = Field(min_length=32)

        # Valid
        config = Config.load_from_dict({"API_KEY": "a" * 32})
        assert len(config.api_key) == 32

        # Invalid
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"API_KEY": "short"})

    def test_string_max_length(self) -> None:
        """Test string maximum length validation."""

        class Config(DotEnvConfig):
            name: str = Field(max_length=10)

        # Valid
        config = Config.load_from_dict({"NAME": "short"})
        assert config.name == "short"

        # Invalid
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"NAME": "verylongname"})

    def test_string_regex(self) -> None:
        """Test string regex validation."""

        class Config(DotEnvConfig):
            email: str = Field(regex=r"^[\w\.-]+@[\w\.-]+\.\w+$")

        # Valid
        config = Config.load_from_dict({"EMAIL": "test@example.com"})
        assert config.email == "test@example.com"

        # Invalid
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"EMAIL": "invalid-email"})

    def test_choices(self) -> None:
        """Test choices validation."""

        class Config(DotEnvConfig):
            env: str = Field(choices=["dev", "test", "prod"])

        # Valid
        config = Config.load_from_dict({"ENV": "dev"})
        assert config.env == "dev"

        # Invalid
        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"ENV": "staging"})

    def test_choices_use_the_allowed_values_equality(self) -> None:
        """Choice validation preserves list-membership comparison order."""

        class Value:
            def __eq__(self, other: object) -> bool:
                return False

        class Choice:
            def __eq__(self, other: object) -> bool:
                return isinstance(other, Value)

        class Config(DotEnvConfig):
            setting: Value = Field(default=Value(), choices=[Choice()])

        assert isinstance(Config.load_from_dict({}).setting, Value)

    def test_choices_preserve_ordered_mapping_equality(self) -> None:
        """Ordered mappings still compare their entry order during choice validation."""
        default = OrderedDict([("first", 1), ("second", 2)])
        choice = OrderedDict([("second", 2), ("first", 1)])

        class Config(DotEnvConfig):
            setting: object = Field(default=default, choices=[choice])

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({})

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "NaN", "Infinity"])
    def test_numeric_constraint_rejects_non_finite_float(self, raw: str) -> None:
        """A bounded float rejects non-finite values instead of bypassing the bound."""

        class Config(DotEnvConfig):
            ratio: float = Field(ge=0)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"RATIO": raw})

        assert exc_info.value.constraint == "finite"

    def test_unconstrained_float_accepts_nan(self) -> None:
        """1.x compatibility: a float without numeric constraints still allows NaN."""

        class Config(DotEnvConfig):
            unset_ratio: float = Field()

        config = Config.load_from_dict({"UNSET_RATIO": "nan"})
        assert math.isnan(config.unset_ratio)


class TestFieldAlias:
    """Test field alias functionality."""

    def test_alias(self) -> None:
        """Test field with alias."""

        class Config(DotEnvConfig):
            postgres_dsn: str = Field(alias="DATABASE_URL")

        config = Config.load_from_dict({"DATABASE_URL": "postgresql://localhost/db"})
        assert config.postgres_dsn == "postgresql://localhost/db"

    def test_alias_priority_over_field_name(self) -> None:
        """Test that alias takes priority over field name."""

        class Config(DotEnvConfig):
            db_url: str = Field(alias="DATABASE_URL")

        # Should use DATABASE_URL, not DB_URL
        config = Config.load_from_dict({"DATABASE_URL": "postgresql://localhost/db"})
        assert config.db_url == "postgresql://localhost/db"


class TestCaseInsensitiveChoices:
    """`Field(case_sensitive=False)` normalizes matching inputs to the declared spelling."""

    def test_choices_load_the_declared_spelling(self) -> None:
        class Config(DotEnvConfig):
            log_level: str = Field(
                default="INFO", choices=["DEBUG", "INFO", "WARNING"], case_sensitive=False
            )

        assert Config.load_from_dict({"LOG_LEVEL": "debug"}).log_level == "DEBUG"

    def test_literal_loads_the_declared_spelling(self) -> None:
        class Config(DotEnvConfig):
            log_level: Literal["DEBUG", "INFO"] = Field(default="INFO", case_sensitive=False)

        assert Config.load_from_dict({"LOG_LEVEL": "debug"}).log_level == "DEBUG"
        assert Config.load_from_dict({"LOG_LEVEL": "debug"}, validate=False).log_level == "DEBUG"

    def test_pep695_literal_alias_loads_the_declared_spelling(self) -> None:
        class Config(DotEnvConfig):
            log_level: LogLevelSetting = Field(case_sensitive=False)

        assert Config.load_from_dict({"LOG_LEVEL": "debug"}).log_level == "DEBUG"

    def test_validate_false_returns_the_same_canonical_value(self) -> None:
        class Config(DotEnvConfig):
            log_level: str = Field(default="INFO", choices=["DEBUG", "INFO"], case_sensitive=False)

        validated = Config.load_from_dict({"LOG_LEVEL": "debug"})
        unvalidated = Config.load_from_dict({"LOG_LEVEL": "debug"}, validate=False)

        assert validated.log_level == unvalidated.log_level == "DEBUG"

    def test_non_matching_input_is_rejected_only_when_validated(self) -> None:
        class Config(DotEnvConfig):
            log_level: str = Field(default="INFO", choices=["DEBUG", "INFO"], case_sensitive=False)

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"LOG_LEVEL": "trace"})

        # Loading still normalizes nothing it cannot match; it never invents a choice.
        assert Config.load_from_dict({"LOG_LEVEL": "trace"}, validate=False).log_level == "trace"

    def test_non_matching_literal_still_fails_coercion_without_validation(self) -> None:
        class Config(DotEnvConfig):
            log_level: Literal["DEBUG", "INFO"] = Field(case_sensitive=False)

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"LOG_LEVEL": "trace"}, validate=False)

    def test_a_default_is_normalized_like_an_external_value(self) -> None:
        class Config(DotEnvConfig):
            log_level: str = Field(default="info", choices=["INFO"], case_sensitive=False)

        assert Config.load_from_dict({}).log_level == "INFO"

    def test_literal_canonicalization_runs_before_choices(self) -> None:
        """A Literal and matching choices both accept the casefolded input."""

        class Config(DotEnvConfig):
            log_level: Literal["DEBUG", "INFO"] = Field(
                default="INFO", choices=["DEBUG", "INFO"], case_sensitive=False
            )

        assert Config.load_from_dict({"LOG_LEVEL": "debug"}).log_level == "DEBUG"

    def test_choices_validate_without_respelling_a_canonical_literal_member(self) -> None:
        """Choices match case-insensitively while the Literal spelling wins.

        Re-spelling the value to the choices spelling would return a value
        outside the field's declared ``Literal`` type.
        """

        class Config(DotEnvConfig):
            log_level: Literal["DEBUG"] = Field(choices=["debug"], case_sensitive=False)

        validated = Config.load_from_dict({"LOG_LEVEL": "debug"})
        unvalidated = Config.load_from_dict({"LOG_LEVEL": "debug"}, validate=False)

        assert validated.log_level == unvalidated.log_level == "DEBUG"

    def test_load_from_the_process_environment_normalizes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            log_level: Literal["WARNING"] = Field(case_sensitive=False)

        monkeypatch.setenv("LOG_LEVEL", "warning")

        assert Config.load(read_dotfiles=False).log_level == "WARNING"


class TestConfigMethods:
    """Test DotEnvConfig methods."""

    def test_dict_method(self) -> None:
        """Test dict() method."""

        class Config(DotEnvConfig):
            name: str = Field(default="test")
            port: int = Field(default=8000)

        config = Config.load_from_dict({})
        result = config.dict()

        assert result == {"name": "test", "port": 8000}

    def test_get_method(self) -> None:
        """Test get() method."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        config = Config.load_from_dict({})

        assert config.get("port") == 8000
        assert config.get("missing") is None
        assert config.get("missing", 3000) == 3000

    def test_repr(self) -> None:
        """Test __repr__ method."""

        class Config(DotEnvConfig):
            name: str = Field(default="test")
            port: int = Field(default=8000)

        config = Config.load_from_dict({})
        repr_str = repr(config)

        assert "Config" in repr_str
        assert "name='test'" in repr_str
        assert "port=8000" in repr_str


"""Test empty string handling for str fields."""


def test_empty_string_preserved_for_str_field():
    """Test that empty strings are preserved for non-optional str fields."""

    class Config(DotEnvConfig):
        name: str = Field()

    config = Config.load_from_dict({"NAME": ""})
    assert config.name == ""
    assert isinstance(config.name, str)


def test_empty_string_becomes_none_for_optional_str():
    """Test that empty strings become None for Optional[str] fields."""

    class Config(DotEnvConfig):
        name: str | None = Field()

    config = Config.load_from_dict({"NAME": ""})
    assert config.name is None


class TestLoadFromDictMappingInputs:
    """`load_from_dict()` reads any read-only `Mapping` as-is."""

    def test_read_only_mapping_supplies_top_level_fields(self) -> None:
        class Config(DotEnvConfig):
            name: str = Field(default="unset")
            port: int = Field(default=80)

        data = MappingProxyType({"NAME": "service", "PORT": "8080"})

        config = Config.load_from_dict(data)

        assert (config.name, config.port) == ("service", 8080)

    def test_read_only_mapping_supplies_nested_sections(self) -> None:
        class Database(DotEnvConfig):
            env_prefix = "DB_"
            host: str = Field(default="localhost")
            port: int = Field(default=5432)

        class App(DotEnvConfig):
            env_prefix = "APP_"
            debug: bool = Field(default=False)
            database: Database = Field(default_factory=Database)

        data = MappingProxyType({"APP_DEBUG": "true", "DB_HOST": "db.internal", "DB_PORT": "6543"})

        config = App.load_from_dict(data)

        assert config.debug is True
        assert (config.database.host, config.database.port) == ("db.internal", 6543)

    def test_read_only_mapping_activates_an_optional_nested_section(self) -> None:
        class Database(DotEnvConfig):
            env_prefix = "DB_"
            host: str = Field(default="localhost")

        class App(DotEnvConfig):
            database: Database | None = Field(default=None)

        config = App.load_from_dict(MappingProxyType({"DB_HOST": "db.internal"}))

        assert config.database is not None
        assert config.database.host == "db.internal"

    def test_read_only_mapping_supplies_fallback_aliases(self) -> None:
        class Config(DotEnvConfig):
            region: str = Field(alias=["NEW_REGION", "OLD_REGION"], default="us-east-1")

        config = Config.load_from_dict(MappingProxyType({"OLD_REGION": "eu-west-1"}))

        assert config.region == "eu-west-1"

    def test_custom_mapping_is_read_without_mutation(self) -> None:
        class ReadTrackingMapping(Mapping[str, str]):
            def __init__(self, values: dict[str, str]) -> None:
                self._values = values
                self.read_keys: list[str] = []

            def __getitem__(self, key: str) -> str:
                self.read_keys.append(key)
                return self._values[key]

            def __iter__(self) -> Iterator[str]:
                return iter(self._values)

            def __len__(self) -> int:
                return len(self._values)

        class Config(DotEnvConfig):
            port: int = Field(default=80)

        values = {"PORT": "8080", "UNUSED": "do-not-read"}
        data = ReadTrackingMapping(values)

        config = Config.load_from_dict(data)

        assert config.port == 8080
        assert "PORT" in data.read_keys
        assert "UNUSED" in data.read_keys
        assert values == {"PORT": "8080", "UNUSED": "do-not-read"}

    def test_eager_validation_reads_unused_mapping_values(self) -> None:
        class GuardOnUnusedMapping(Mapping[str, str]):
            def __getitem__(self, key: str) -> str:
                if key == "UNUSED":
                    raise RuntimeError("unused value was read eagerly")
                return "8080"

            def __iter__(self) -> Iterator[str]:
                return iter(("PORT", "UNUSED"))

            def __len__(self) -> int:
                return 2

        class Config(DotEnvConfig):
            port: int = Field(default=80)

        with pytest.raises(RuntimeError, match="unused value was read eagerly"):
            Config.load_from_dict(GuardOnUnusedMapping())

    def test_read_only_mapping_keys_are_checked_by_a_forbid_policy(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            port: int = Field(default=1)

        data = MappingProxyType({"APP_PORT": "2", "APP_PROT": "9000"})

        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load_from_dict(data)

        assert exc_info.value.env_var_name == "APP_PROT"

    @pytest.mark.parametrize(
        "bad_input",
        [
            None,
            [("VALUE", "hunter2")],
            (("VALUE", "hunter2"),),
            "hunter2",
            b"hunter2",
            bytearray(b"hunter2"),
            123,
        ],
    )
    def test_rejects_non_mapping_inputs_before_field_resolution_or_environ_read(
        self,
        bad_input: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("VALUE", "from_env")
        side_effects: list[str] = []

        class Config(DotEnvConfig):
            value: str = Field(default_factory=lambda: side_effects.append("default") or "default")

            def post_load(self) -> None:
                side_effects.append("post_load")

        for validate in (True, False):
            with pytest.raises(TypeError) as exc_info:
                Config.load_from_dict(bad_input, validate=validate)

            message = str(exc_info.value)
            assert "mapping" in message.lower()
            assert type(bad_input).__name__ in message
            assert_secret_absent_from_chain(exc_info.value, "hunter2", "from_env")
            assert side_effects == []

    @pytest.mark.parametrize("bad_key", [987654, b"SECRET_KEY", None])
    def test_rejects_non_string_mapping_keys_without_echoing_keys_or_values(
        self,
        bad_key: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("VALUE", "from_env")
        side_effects: list[str] = []

        class Config(DotEnvConfig):
            value: str = Field(default_factory=lambda: side_effects.append("default") or "default")

            def post_load(self) -> None:
                side_effects.append("post_load")

        bad_data: Any = {bad_key: "hunter2"}
        for validate in (True, False):
            with pytest.raises(TypeError) as exc_info:
                Config.load_from_dict(bad_data, validate=validate)

            message = str(exc_info.value)
            assert "key" in message.lower()
            assert type(bad_key).__name__ in message
            assert_secret_absent_from_chain(exc_info.value, "hunter2", "987654", "SECRET_KEY")
            assert side_effects == []

    @pytest.mark.parametrize(
        ("key", "bad_value"),
        [
            ("PORT", 8000),
            ("NAME", 123),
            ("VALUE", None),
            ("DEBUG", True),
            ("SECRET_UNUSED", ["hunter2"]),
        ],
    )
    def test_rejects_non_string_mapping_values_without_echoing_keys_or_values(
        self,
        key: str,
        bad_value: Any,
    ) -> None:
        side_effects: list[str] = []

        class Config(DotEnvConfig):
            value: str = Field(default_factory=lambda: side_effects.append("default") or "default")
            port: int = Field(default=80)
            name: str = Field(default="unnamed")
            debug: bool = Field(default=False)

            def post_load(self) -> None:
                side_effects.append("post_load")

        bad_data: Any = {key: bad_value}
        for validate in (True, False):
            with pytest.raises(TypeError) as exc_info:
                Config.load_from_dict(bad_data, validate=validate)

            message = str(exc_info.value)
            assert "value" in message.lower()
            assert type(bad_value).__name__ in message
            needles = [key, "hunter2"]
            if isinstance(bad_value, int) and not isinstance(bad_value, bool):
                needles.append(str(bad_value))
            assert_secret_absent_from_chain(exc_info.value, *needles)
            assert side_effects == []

    @pytest.mark.parametrize(
        "invalid",
        ["false", "true", 0, 1, ["hunter2"]],
        ids=["str-false", "str-true", "int-zero", "int-one", "list"],
    )
    def test_rejects_non_bool_validate_option(self, invalid: Any) -> None:
        side_effects: list[str] = []

        class Config(DotEnvConfig):
            value: str = Field(default_factory=lambda: side_effects.append("default") or "default")

            def post_load(self) -> None:
                side_effects.append("post_load")

        with pytest.raises(TypeError) as exc_info:
            Config.load_from_dict({"VALUE": "x"}, validate=invalid)

        message = str(exc_info.value)
        assert "validate" in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")
        assert side_effects == []


def test_empty_string_with_default():
    """Test empty string behavior with default values."""

    class Config(DotEnvConfig):
        name: str = Field(default="default_name")

    config = Config.load_from_dict({"NAME": ""})
    assert config.name == ""  # Empty string overrides default


def test_whitespace_only_strings_preserved():
    """Test that whitespace-only strings are preserved for str fields."""

    class Config(DotEnvConfig):
        value: str = Field()

    config = Config.load_from_dict({"VALUE": "   "})
    assert config.value == "   "
    assert len(config.value) == 3


def _assert_class_state(config_cls: Any, value: object) -> None:
    """Assert `CONSTANT` is class state, not an environment-backed field."""
    assert "CONSTANT" not in config_cls.get_fields()
    assert value == config_cls.CONSTANT


class TestClassVarAnnotations:
    """`ClassVar` declares class state, never an environment-backed field."""

    def test_bare_classvar(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: ClassVar = "class-state"

        _assert_class_state(Config, "class-state")

    def test_subscripted_classvar(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: ClassVar[int] = 5

        _assert_class_state(Config, 5)

    def test_qualified_classvar(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: typing.ClassVar[int] = 5

        _assert_class_state(Config, 5)

    def test_annotated_classvar(self) -> None:
        class Config(DotEnvConfig):
            CONSTANT: Annotated[ClassVar[int], "metadata"] = 5

        _assert_class_state(Config, 5)

    def test_annotated_forward_ref_classvar(self) -> None:
        annotation: object = Annotated[ForwardRef("ClassVar[int]"), "metadata"]  # ty: ignore[invalid-type-form]  # Deliberate runtime forward-ref shape.
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {"__annotations__": {"CONSTANT": annotation}, "CONSTANT": 5},
        )

        _assert_class_state(config_cls, 5)

    def test_bare_forward_ref_classvar(self) -> None:
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"CONSTANT": ForwardRef("typing_only.ClassVar[int]")},
                "CONSTANT": 5,
            },
        )

        _assert_class_state(config_cls, 5)

    def test_classvar_value_is_available_to_later_annotations(self) -> None:
        class Config(DotEnvConfig):
            DEFAULT_MODE: ClassVar = "fast"
            mode: Literal[DEFAULT_MODE] = Field(default=DEFAULT_MODE)  # type: ignore[reportInvalidTypeForm]  # ty: ignore[invalid-type-form]  # Exercise a runtime class constant in an annotation.

        assert Config.DEFAULT_MODE == "fast"
        assert set(Config.get_fields()) == {"mode"}
        assert typing.get_args(Config.get_fields()["mode"][0]) == ("fast",)
        assert Config.load_from_dict({}).mode == "fast"

    def test_classvar_descriptor_is_preserved(self) -> None:
        class Descriptor:
            def __set_name__(self, owner: type, name: str) -> None:
                self.name = name

            def __get__(self, instance: object, owner: type) -> str:
                return f"descriptor:{self.name}"

        class Config(DotEnvConfig):
            CONSTANT: ClassVar[Descriptor] = Descriptor()

        assert "CONSTANT" not in Config.get_fields()
        assert Config.CONSTANT == "descriptor:CONSTANT"
        assert Config().CONSTANT == "descriptor:CONSTANT"

    def test_classvar_only_class_has_no_fields(self) -> None:
        class Config(DotEnvConfig):
            name: ClassVar[str] = "fixed"
            shared: ClassVar[list[str]] = []

        assert Config.get_fields() == {}
        assert Config.name == "fixed"
        assert Config.shared == []

    def test_user_defined_classvar_class_is_a_field_type(self) -> None:
        class Config(DotEnvConfig):
            class ClassVar:  # deliberately shadows typing.ClassVar
                marker = "user"

            value: ClassVar = Field(default="loaded")

        assert "value" in Config.get_fields()
        assert Config.ClassVar.marker == "user"

    def test_get_fields_exposes_runtime_type_objects(self) -> None:
        class Section(DotEnvConfig):
            port: int = Field(default=1)

        class Config(DotEnvConfig):
            section: Section = Field(default_factory=Section)
            hosts: list[str] = Field(default_factory=list)

        fields = Config.get_fields()

        section_type, _ = fields["section"]
        assert isinstance(section_type, type)
        assert issubclass(section_type, DotEnvConfig)
        hosts_type, _ = fields["hosts"]
        assert not isinstance(hosts_type, type)
        assert hosts_type == list[str]


class TestFieldTypeAnnotationFidelity:
    """Resolution only follows real annotations, not typing metadata or values."""

    def test_builtin_named_field_uses_the_builtin_type(self) -> None:
        class Config(DotEnvConfig):
            int: int = Field(default=1)  # type: ignore[reportGeneralTypeIssues, reportInvalidTypeForm]  # Builtin shadowing is intentional.

        assert Config.get_fields()["int"][0] is int
        assert Config.load_from_dict({"INT": "5"}).int == 5

    def test_builtin_named_field_inside_generic_uses_the_builtin_type(self) -> None:
        class Config(DotEnvConfig):
            int: list[int] = Field(default_factory=list)  # type: ignore[reportGeneralTypeIssues, reportInvalidTypeForm]  # Builtin shadowing is intentional.

        assert Config.get_fields()["int"][0] == list[int]
        assert Config.load_from_dict({"INT": "1,2"}).int == [1, 2]

    @pytest.mark.parametrize("default", [None, ...], ids=["none", "ellipsis"])
    def test_builtin_named_field_with_sentinel_default_inside_generic(self, default: Any) -> None:
        """A sentinel default must not replace a builtin used as a type argument."""

        class Config(DotEnvConfig):
            int: list[int] = default  # type: ignore[assignment]  # Builtin shadowing is intentional.

        assert Config.get_fields()["int"][0] == list[int]
        assert Config.load_from_dict({"INT": "1,2"}).int == [1, 2]

    def test_builtin_named_string_field_with_string_default_uses_the_builtin_type(self) -> None:
        class Config(DotEnvConfig):
            str: str = "default"  # type: ignore[assignment]  # Builtin shadowing is intentional.

        assert Config.get_fields()["str"][0] is str
        assert Config.load_from_dict({}).str == "default"
        assert Config.load_from_dict({"STR": "loaded"}).str == "loaded"

    def test_builtin_named_field_with_none_default_uses_the_builtin_type(self) -> None:
        class Config(DotEnvConfig):
            int: int = None  # type: ignore[assignment]  # ty: ignore[invalid-assignment]  # Builtin shadowing is intentional.

        assert Config.get_fields()["int"][0] is int
        assert Config.load_from_dict({"INT": "5"}).int == 5

    def test_builtin_named_field_with_none_default_inside_optional_generic(self) -> None:
        class Config(DotEnvConfig):
            int: list[int] | None = None  # type: ignore[assignment]  # Builtin shadowing is intentional.

        assert Config.get_fields()["int"][0] == (list[int] | None)
        assert Config.load_from_dict({"INT": "1,2"}).int == [1, 2]

    def test_builtin_named_field_with_string_default_inside_generic(self) -> None:
        class Config(DotEnvConfig):
            str: list[str] = "a,b"  # type: ignore[assignment]  # ty: ignore[invalid-assignment]  # Builtin shadowing is intentional.

        assert Config.get_fields()["str"][0] == list[str]
        assert Config.load_from_dict({}).str == ["a", "b"]
        assert Config.load_from_dict({"STR": "c,d"}).str == ["c", "d"]

    def test_builtin_named_required_field_preserves_ellipsis_type_syntax(self) -> None:
        class Variadic(DotEnvConfig):
            str: tuple[str, ...] = ...  # type: ignore[assignment]  # ty: ignore[invalid-assignment]  # Builtin shadowing is intentional.

        class Callback(DotEnvConfig):
            str: Callable[..., str] = ...  # type: ignore[assignment]  # ty: ignore[invalid-assignment]  # Builtin shadowing is intentional.

        assert Variadic.get_fields()["str"][0] == tuple[str, ...]
        assert Variadic.load_from_dict({"STR": "a,b"}).str == ("a", "b")
        assert Callback.get_fields()["str"][0] == Callable[..., str]
        with pytest.raises(MissingFieldError):
            Callback.load_from_dict({})

    def test_ellipsis_default_keeps_ellipsis_inside_the_annotation(self) -> None:
        """`...` marks a field required; it is never a shadowed type name."""

        class Variadic(DotEnvConfig):
            pair: tuple[str, ...] = ...  # type: ignore[assignment]  # ty: ignore[invalid-assignment]  # Ellipsis is the required-field spelling, not a value.

        class Callback(DotEnvConfig):
            handler: Callable[..., str] = ...  # type: ignore[assignment]  # ty: ignore[invalid-assignment]  # Ellipsis is the required-field spelling, not a value.

        assert Variadic.get_fields()["pair"][0] == tuple[str, ...]
        assert Variadic.load_from_dict({"PAIR": "a,b"}).pair == ("a", "b")
        assert Callback.get_fields()["handler"][0] == Callable[..., str]
        with pytest.raises(MissingFieldError):
            Variadic.load_from_dict({})

    @pytest.mark.parametrize(
        ("annotation", "default", "expected_type"),
        [
            pytest.param(type, type, type, id="type-object-default"),
            pytest.param("str", "str", str, id="string-annotation-matching-default"),
            pytest.param(None, None, None, id="none-annotation-and-default"),
        ],
    )
    def test_annotation_matching_the_default_is_not_rewritten(
        self, annotation: Any, default: Any, expected_type: Any
    ) -> None:
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {"__annotations__": {"value": annotation}, "value": default},
        )

        assert config_cls.get_fields()["value"][0] is expected_type
        loaded: Any = config_cls.load_from_dict({})
        assert loaded.value == default

    def test_generic_type_parameter_resolves_on_the_config_class(self) -> None:
        class Config[T](DotEnvConfig):
            value: T

        assert Config.get_fields()["value"][0] is Config.__type_params__[0]

    def test_annotated_string_metadata_is_not_treated_as_forward_reference(self) -> None:
        class Config(DotEnvConfig):
            value: Annotated[int, "not a python type!"] = Field(default=1)

        field_type, _ = Config.get_fields()["value"]

        assert typing.get_origin(field_type) is Annotated
        assert typing.get_args(field_type) == (int, "not a python type!")

    def test_shadowed_annotated_generic_restores_builtin_type(self) -> None:
        sentinel: Any = Field(default_factory=list)
        config_cls: Any = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"int": Annotated[list[sentinel], "meta"]},
                "int": sentinel,
            },
        )

        assert config_cls.get_fields()["int"][0] == list[int]
        assert config_cls.load_from_dict({"INT": "1,2"}).int == [1, 2]

        class ClassSyntax(DotEnvConfig):
            int: Annotated[list[int], "meta"] = Field(default_factory=list)  # type: ignore[reportGeneralTypeIssues, reportInvalidTypeForm]  # Builtin shadowing is intentional.

        field_type = ClassSyntax.get_fields()["int"][0]
        inner = (
            typing.get_args(field_type)[0]
            if typing.get_origin(field_type) is Annotated
            else field_type
        )
        assert inner == list[int]
        assert "FieldInfo" not in repr(field_type)

    def test_literal_values_are_not_resolved_as_types(self) -> None:
        class Config(DotEnvConfig):
            mode: Literal["fast", "slow"] = Field(default="fast")

        field_type, _ = Config.get_fields()["mode"]

        assert typing.get_args(field_type) == ("fast", "slow")
        assert Config.load_from_dict({"MODE": "slow"}).mode == "slow"


class TestInternalModuleImports:
    @pytest.mark.parametrize(
        "module_name",
        [
            "dotenvmodel._hooks",
            "dotenvmodel._extra_policy",
            "dotenvmodel._staging",
            "dotenvmodel._field_pipeline",
            "dotenvmodel._single_field",
        ],
        ids=["hooks", "extra-policy", "staging", "field-pipeline", "single-field"],
    )
    def test_import_does_not_load_config_at_runtime(self, module_name: str) -> None:
        """Each extracted module imports independently of the config facade."""
        package_dir = Path(__file__).resolve().parents[1] / "dotenvmodel"
        script = """
import importlib
import sys
import types

package = types.ModuleType("dotenvmodel")
package.__path__ = [sys.argv[2]]
sys.modules["dotenvmodel"] = package
importlib.import_module(sys.argv[1])
assert "dotenvmodel.config" not in sys.modules
"""

        result = subprocess.run(
            [sys.executable, "-c", script, module_name, str(package_dir)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        assert result.returncode == 0, result.stderr or result.stdout

    def test_suggestions_module_imports_only_the_standard_library(self) -> None:
        """The shared close-match engine sits at the bottom of the import graph."""
        package_dir = Path(__file__).resolve().parents[1] / "dotenvmodel"
        script = """
import importlib
import sys
import types

package = types.ModuleType("dotenvmodel")
package.__path__ = [sys.argv[1]]
sys.modules["dotenvmodel"] = package
importlib.import_module("dotenvmodel._suggestions")
siblings = sorted(
    name
    for name in sys.modules
    if name.startswith("dotenvmodel.") and name != "dotenvmodel._suggestions"
)
assert not siblings, siblings
"""

        result = subprocess.run(
            [sys.executable, "-c", script, str(package_dir)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

        assert result.returncode == 0, result.stderr or result.stdout


if sys.version_info >= (3, 13):

    class TestNestedClassVarWrappers:
        """`typing` rejects these nestings before 3.13, so they run where valid."""

        def test_final_wrapped_classvar(self) -> None:
            class Config(DotEnvConfig):
                CONSTANT: Final[ClassVar[int]] = 5  # type: ignore[reportInvalidTypeForm]  # Deliberate redundant runtime nesting.

            _assert_class_state(Config, 5)

        def test_classvar_of_final(self) -> None:
            class Config(DotEnvConfig):
                CONSTANT: ClassVar[Final[int]] = 5  # type: ignore[reportInvalidTypeForm, reportAssignmentType]  # Deliberate redundant runtime nesting.

            _assert_class_state(Config, 5)
