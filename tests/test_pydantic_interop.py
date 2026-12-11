"""Behavioural tests for the Pydantic v2 integration of dotenvmodel types.

The integration is optional: Pydantic is a development dependency used only to
prove that ``SecretStr``, the DSN types, and ``DotEnvConfig`` behave as native
``BaseModel`` fields without becoming runtime dependencies of the package.
"""

import subprocess
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Literal, NoReturn
from uuid import UUID

import pytest
from pydantic import BaseModel, ValidationError, create_model

from dotenvmodel import (
    BaseDsn,
    DotEnvConfig,
    Field,
    FieldInfo,
    HttpUrl,
    Json,
    PostgresDsn,
    RedisDsn,
    SecretStr,
)
from dotenvmodel._constants import SENSITIVE_MASK
from dotenvmodel.loading import LoadParams
from tests.conftest import assert_secret_absent_from_chain


class CustomDsn(BaseDsn):
    """A custom DSN subclass exercising the inherited Pydantic hook."""

    allowed_schemes = ("custom",)


class Credential(Enum):
    """An enum whose member values are themselves secret material."""

    PROD = SecretStr("prod-token")
    DEV = SecretStr("dev-token")


type CredentialAlias = Credential


class Section(DotEnvConfig):
    """A nested configuration section shared by the interop tests."""

    token: SecretStr = Field()
    host: HttpUrl = Field(default=HttpUrl("http://localhost"))


type SectionAlias = Section


class FlatConfig(DotEnvConfig):
    """A flat config covering every masking decision JSON serialization makes."""

    api_key: SecretStr = Field()
    endpoint: HttpUrl = Field()
    database_url: PostgresDsn = Field()
    note: str = Field(default="plain", sensitive=True)
    scopes: list[SecretStr] = Field(default_factory=list)
    webhooks: list[str] = Field(default_factory=list, sensitive=True)
    section: Section = Field()


FLAT_INPUT = {
    "api_key": "s3cr3t-api-key",
    "endpoint": "https://api.example.com/v1",
    "database_url": "postgresql://dbuser:dbpass@db.example.com:5432/app",
    "note": "a-plain-secret",
    "scopes": [SecretStr("scope-a"), SecretStr("scope-b")],
    "webhooks": ["https://hooks.example.com/a"],
    "section": {"token": "section-secret"},
}


class TestSecretStrInterop:
    """`SecretStr` keeps its wrapper in Python mode and masks every JSON surface."""

    def test_accepts_str_and_instance_and_preserves_wrapper(self) -> None:
        class Model(BaseModel):
            key: SecretStr

        from_str = Model.model_validate({"key": "hunter2"})
        from_instance = Model.model_validate({"key": SecretStr("hunter2")})

        dumped = from_str.model_dump(mode="python")
        assert isinstance(dumped["key"], SecretStr)
        assert dumped["key"].get_secret_value() == "hunter2"
        assert from_instance.key.get_secret_value() == "hunter2"

    def test_json_dump_and_dump_json_replace_the_value_with_the_mask(self) -> None:
        class Model(BaseModel):
            key: SecretStr
            optional_key: SecretStr | None = None

        model = Model.model_validate({"key": "hunter2"})

        assert model.model_dump(mode="json") == {
            "key": SENSITIVE_MASK,
            "optional_key": None,
        }
        assert model.model_dump_json() == '{"key":"**********","optional_key":null}'

    def test_validate_json_accepts_plain_text_and_masks_the_dump(self) -> None:
        class Model(BaseModel):
            key: SecretStr

        model = Model.model_validate_json('{"key":"hunter2"}')

        assert model.key.get_secret_value() == "hunter2"
        assert model.model_dump(mode="json")["key"] == SENSITIVE_MASK

    def test_subclass_is_constructed_and_preserved(self) -> None:
        class ApiKey(SecretStr):
            pass

        class Model(BaseModel):
            key: ApiKey

        model = Model.model_validate({"key": "hunter2"})

        assert isinstance(model.key, ApiKey)
        assert isinstance(model.model_dump(mode="python")["key"], ApiKey)
        assert model.model_dump(mode="json")["key"] == SENSITIVE_MASK

    def test_json_schema_is_a_write_only_password(self) -> None:
        class Model(BaseModel):
            key: SecretStr
            optional_key: SecretStr | None = None

        properties = Model.model_json_schema()["properties"]
        optional = properties["optional_key"]["anyOf"]
        assert any(
            item.get("format") == "password" and item.get("writeOnly") is True for item in optional
        )
        assert properties["key"]["type"] == "string"
        assert properties["key"]["format"] == "password"
        assert properties["key"]["writeOnly"] is True

    def test_invalid_input_reports_the_type_without_a_secret_value(self) -> None:
        class Model(BaseModel):
            key: SecretStr
            port: int

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"key": "hunter2", "port": "not-an-integer"})

        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_subclass_rejection_does_not_leak_the_rejected_value(self) -> None:
        class StrictKey(SecretStr):
            def __init__(self, value: str) -> None:
                if len(value) < 8:
                    raise ValueError(f"key too short: {value}")
                super().__init__(value)

        class Model(BaseModel):
            key: StrictKey

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"key": "short"})

        assert_secret_absent_from_chain(exc_info.value, "short")
        error = exc_info.value.errors()[0]
        context = error.get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        assert_secret_absent_from_chain(context_error, "short")
        error_input = error["input"]
        assert not hasattr(error_input, "raw")


class TestDsnInterop:
    """DSN hooks validate the concrete subclass and round-trip JSON losslessly."""

    @pytest.mark.parametrize(
        ("dsn_type", "value"),
        [
            pytest.param(HttpUrl, "https://api.example.com/v1", id="http-url"),
            pytest.param(PostgresDsn, "postgresql://user:pass@db.example.com/app", id="postgres"),
            pytest.param(RedisDsn, "redis://cache.example.com:6380/2", id="redis"),
            pytest.param(CustomDsn, "custom://service.example.com/resource", id="custom"),
        ],
    )
    def test_str_is_validated_into_the_declared_subclass(
        self, dsn_type: type[BaseDsn], value: str
    ) -> None:
        model_cls = create_model("DsnModel", dsn=(dsn_type, ...))
        model = model_cls.model_validate({"dsn": value})
        dumped = model.model_dump(mode="python")

        assert isinstance(dumped["dsn"], dsn_type)
        assert str(dumped["dsn"]) == value
        assert model.model_dump(mode="json")["dsn"] == value
        assert type(model.model_dump(mode="json")["dsn"]) is str

    def test_instance_is_accepted_unchanged(self) -> None:
        class Model(BaseModel):
            dsn: PostgresDsn

        dsn = PostgresDsn("postgresql://user:pass@db.example.com/app")
        model = Model.model_validate({"dsn": dsn})

        assert model.dsn is dsn

    def test_validate_json_round_trips_a_usable_connection_string(self) -> None:
        class Model(BaseModel):
            dsn: PostgresDsn

        raw = "postgresql+asyncpg://user:p%40ss@db.example.com:6432/app?sslmode=require"
        model = Model.model_validate_json(f'{{"dsn":"{raw}"}}')

        assert model.dsn.password == "p@ss"
        assert model.model_dump(mode="json")["dsn"] == raw

    def test_json_schema_is_a_uri_string(self) -> None:
        class Model(BaseModel):
            dsn: HttpUrl
            optional_dsn: PostgresDsn | None = None

        properties = Model.model_json_schema()["properties"]
        optional = properties["optional_dsn"]["anyOf"]
        assert any(item.get("format") == "uri" for item in optional)
        assert properties["dsn"]["type"] == "string"
        assert properties["dsn"]["format"] == "uri"

    def test_invalid_dsn_error_never_contains_the_password(self) -> None:
        class Model(BaseModel):
            dsn: PostgresDsn

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"dsn": "postgresql://dbuser:supersecret@example.com:notaport/db"})

        assert_secret_absent_from_chain(exc_info.value, "supersecret")

    def test_scheme_less_input_does_not_leak_its_password(self) -> None:
        class Model(BaseModel):
            dsn: HttpUrl

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"dsn": "admin:supersecret@example.com"})

        assert_secret_absent_from_chain(exc_info.value, "supersecret")

    def test_custom_subclass_rejection_does_not_leak_credentials(self) -> None:
        class RejectingDsn(BaseDsn):
            @classmethod
            def _parse_url(cls, value: str) -> NoReturn:
                raise ValueError(f"rejected connection string: {value}")

        class Model(BaseModel):
            dsn: RejectingDsn

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"dsn": "custom://user:supersecret@example.com/db"})

        assert_secret_absent_from_chain(exc_info.value, "supersecret")
        error = exc_info.value.errors()[0]
        context = error.get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        assert_secret_absent_from_chain(context_error, "supersecret")
        error_input = error["input"]
        assert not hasattr(error_input, "raw")


class TestDotEnvConfigInterop:
    """Embedding a config as a Pydantic field validates mappings hermetically."""

    def test_python_dump_preserves_wrappers_and_json_dump_masks(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        model = Model.model_validate({"cfg": FLAT_INPUT})
        dumped = model.model_dump(mode="python")

        assert isinstance(dumped["cfg"]["api_key"], SecretStr)
        assert isinstance(dumped["cfg"]["endpoint"], HttpUrl)
        assert isinstance(dumped["cfg"]["database_url"], PostgresDsn)
        assert [scope.get_secret_value() for scope in dumped["cfg"]["scopes"]] == [
            "scope-a",
            "scope-b",
        ]
        assert dumped["cfg"]["note"] == "a-plain-secret"
        assert isinstance(dumped["cfg"]["section"]["token"], SecretStr)

        masked = model.model_dump(mode="json")["cfg"]
        assert masked["api_key"] == SENSITIVE_MASK
        assert masked["note"] == SENSITIVE_MASK
        assert masked["scopes"] == SENSITIVE_MASK
        assert masked["webhooks"] == SENSITIVE_MASK
        assert masked["section"]["token"] == SENSITIVE_MASK
        assert masked["endpoint"] == "https://api.example.com/v1"
        assert masked["database_url"] == FLAT_INPUT["database_url"]
        assert masked["section"]["host"] == "http://localhost"

    def test_dump_json_uses_the_same_masking(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        model = Model.model_validate({"cfg": FLAT_INPUT})
        dumped = model.model_dump_json()

        assert '"api_key":"**********"' in dumped
        assert '"scopes":"**********"' in dumped
        assert f'"database_url":"{FLAT_INPUT["database_url"]}"' in dumped

    def test_instance_is_accepted_unchanged(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        config = Model.model_validate({"cfg": FLAT_INPUT}).cfg
        again = Model.model_validate({"cfg": config}).cfg

        assert again is config

    def test_sensitive_dsn_field_is_masked_although_dsns_round_trip(self) -> None:
        class Config(DotEnvConfig):
            database_url: PostgresDsn = Field(sensitive=True)

        class Model(BaseModel):
            cfg: Config

        model = Model.model_validate(
            {"cfg": {"database_url": "postgresql://dbuser:dbpass@db.example.com/app"}}
        )

        assert isinstance(model.cfg.database_url, PostgresDsn)
        assert model.model_dump(mode="json")["cfg"]["database_url"] == SENSITIVE_MASK

    def test_nested_sensitive_plain_value_is_masked_in_json(self) -> None:
        class Credentials(DotEnvConfig):
            password: str = Field(sensitive=True)

        class Config(DotEnvConfig):
            credentials: Credentials = Field()

        class Model(BaseModel):
            cfg: Config

        model = Model.model_validate({"cfg": {"credentials": {"password": "nested-secret"}}})

        assert model.model_dump(mode="python")["cfg"]["credentials"]["password"] == (
            "nested-secret"
        )
        assert model.model_dump(mode="json")["cfg"]["credentials"]["password"] == (SENSITIVE_MASK)
        assert "nested-secret" not in model.model_dump_json()

    def test_optional_sensitive_none_remains_null_in_json(self) -> None:
        class Config(DotEnvConfig):
            password: str | None = Field(default=None, sensitive=True)

        class Model(BaseModel):
            cfg: Config

        model = Model.model_validate({"cfg": {}})

        assert model.model_dump(mode="json") == {"cfg": {"password": None}}
        assert model.model_dump_json() == '{"cfg":{"password":null}}'

    def test_validate_json_builds_the_config_from_a_mapping(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        model = Model.model_validate_json(
            '{"cfg": {'
            '"api_key": "s3cr3t-api-key",'
            '"endpoint": "https://api.example.com/v1",'
            '"database_url": "postgresql://dbuser:dbpass@db.example.com:5432/app",'
            '"section": {"token": "section-secret"}'
            "}}"
        )

        assert model.cfg.api_key.get_secret_value() == "s3cr3t-api-key"
        assert model.model_dump(mode="json")["cfg"]["section"]["token"] == SENSITIVE_MASK

    def test_empty_mapping_resolves_required_defaults(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        class Model(BaseModel):
            cfg: Config

        model = Model.model_validate({"cfg": {}})

        assert model.cfg.port == 8000

    def test_json_schema_describes_the_config_as_an_optional_property_object(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        schema = Model.model_json_schema()["properties"]["cfg"]

        assert "required" not in schema
        assert schema["type"] == "object"
        assert schema["properties"]["api_key"]["format"] == "password"
        assert schema["properties"]["endpoint"]["format"] == "uri"
        assert schema["properties"]["section"]["type"] == "object"

    def test_serialization_mode_json_schema_describes_the_dumped_object(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        schema = Model.model_json_schema(mode="serialization")["properties"]["cfg"]

        assert schema["type"] == "object"
        assert {"api_key", "section"} <= set(schema["properties"])

    def test_missing_required_field_becomes_a_validation_error(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        incomplete = dict(FLAT_INPUT)
        del incomplete["api_key"]

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": incomplete})

        assert "api_key" in str(exc_info.value)
        assert_secret_absent_from_chain(exc_info.value, "s3cr3t-api-key")

    def test_unknown_field_becomes_a_validation_error(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        with pytest.raises(ValidationError, match="unknown override field 'bogus'"):
            Model.model_validate({"cfg": {**FLAT_INPUT, "bogus": 1}})

    def test_non_mapping_section_becomes_a_validation_error(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        with pytest.raises(ValidationError, match="must be a mapping of field names"):
            Model.model_validate({"cfg": {**FLAT_INPUT, "section": 5}})

    def test_non_mapping_config_input_becomes_a_validation_error(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        with pytest.raises(ValidationError, match="instance or a mapping"):
            Model.model_validate({"cfg": "not-a-config"})

    def test_programming_error_in_post_load_propagates(self) -> None:
        class BrokenConfig(DotEnvConfig):
            port: int = Field(default=8000)

            def post_load(self) -> None:
                raise RuntimeError("post_load defect")

        class Model(BaseModel):
            cfg: BrokenConfig

        with pytest.raises(RuntimeError, match="post_load defect"):
            Model.model_validate({"cfg": {}})

    def test_validation_error_does_not_expose_a_sensitive_mapping_value(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": {**FLAT_INPUT, "endpoint": "not-a-url"}})

        assert_secret_absent_from_chain(
            exc_info.value, "s3cr3t-api-key", "a-plain-secret", "section-secret"
        )
        error = exc_info.value.errors()[0]
        context = error.get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        assert_secret_absent_from_chain(
            context_error, "s3cr3t-api-key", "a-plain-secret", "section-secret"
        )
        error_input = error["input"]
        assert not hasattr(error_input, "raw")
        serialized_error = exc_info.value.json()
        assert "s3cr3t-api-key" not in serialized_error
        assert "a-plain-secret" not in serialized_error
        assert "section-secret" not in serialized_error

    def test_cyclic_section_schema_generation_terminates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class NodeA(DotEnvConfig):
            pass

        class NodeB(DotEnvConfig):
            pass

        monkeypatch.setattr(NodeA, "_fields", {"child": (NodeB, FieldInfo())})
        monkeypatch.setattr(NodeB, "_fields", {"parent": (NodeA, FieldInfo())})

        class Model(BaseModel):
            cfg: NodeA

        properties = Model.model_json_schema()["properties"]["cfg"]["properties"]

        assert "child" in properties
        assert properties["child"]["type"] == "object"

    def test_aliased_nested_section_is_recognised(self) -> None:
        class Config(DotEnvConfig):
            section: SectionAlias = Field()

        class Model(BaseModel):
            cfg: Config

        model = Model.model_validate({"cfg": {"section": {"token": "aliased"}}})

        dumped = model.model_dump(mode="json")["cfg"]["section"]
        assert dumped["token"] == SENSITIVE_MASK
        assert dumped["host"] == "http://localhost"

    def test_leaf_type_without_a_pydantic_schema_still_round_trips(self) -> None:
        class Config(DotEnvConfig):
            payload: Json[dict[str, int]] = Field(default_factory=dict)

        class Model(BaseModel):
            cfg: Config

        model = Model.model_validate({"cfg": {"payload": {"retries": 3}}})

        assert model.model_dump(mode="json")["cfg"]["payload"] == {"retries": 3}
        assert "payload" in Model.model_json_schema()["properties"]["cfg"]["properties"]

    def test_sensitive_enum_value_is_masked_and_schema_generation_still_works(self) -> None:
        class Config(DotEnvConfig):
            credential: Credential = Field(default=Credential.PROD)
            aliased_credential: CredentialAlias = Field(default=Credential.PROD)

        class Model(BaseModel):
            cfg: Config

        model = Model.model_validate(
            {"cfg": {"credential": Credential.DEV, "aliased_credential": Credential.DEV}}
        )

        dumped = model.model_dump(mode="json")["cfg"]
        assert dumped["credential"] == SENSITIVE_MASK
        assert dumped["aliased_credential"] == SENSITIVE_MASK
        schema_properties = Model.model_json_schema()["properties"]["cfg"]["properties"]
        assert "credential" in schema_properties
        assert "aliased_credential" in schema_properties

    def test_sensitive_enum_collection_is_masked_and_schema_generation_still_works(self) -> None:
        class Config(DotEnvConfig):
            credentials: list[Credential] = Field(default_factory=list)

        class Model(BaseModel):
            cfg: Config

        model = Model.model_validate({"cfg": {"credentials": [Credential.DEV]}})

        assert model.model_dump(mode="json")["cfg"]["credentials"] == SENSITIVE_MASK
        assert "credentials" in Model.model_json_schema()["properties"]["cfg"]["properties"]

    def test_explicitly_sensitive_choice_values_stay_out_of_json_schema(self) -> None:
        class Deployment(Enum):
            PROD = "deployment-secret"

        class Config(DotEnvConfig):
            credential: Literal["literal-secret"] = Field(sensitive=True)
            deployment: Deployment = Field(sensitive=True)

        class Model(BaseModel):
            cfg: Config

        model = Model.model_validate(
            {"cfg": {"credential": "literal-secret", "deployment": "deployment-secret"}}
        )

        dumped = model.model_dump(mode="json")["cfg"]
        assert dumped == {"credential": SENSITIVE_MASK, "deployment": SENSITIVE_MASK}
        schema = repr(Model.model_json_schema())
        assert "literal-secret" not in schema
        assert "deployment-secret" not in schema

    def test_supported_leaf_types_use_pydantic_json_serializers(self) -> None:
        class Config(DotEnvConfig):
            path: Path = Field()
            price: Decimal = Field()
            created_at: datetime = Field()
            timeout: timedelta = Field()
            request_id: UUID = Field()
            ports: set[int] = Field()
            payload: Json[dict[str, int]] = Field()

        class Model(BaseModel):
            cfg: Config

        model = Model.model_validate(
            {
                "cfg": {
                    "path": "/tmp/example",
                    "price": "12.50",
                    "created_at": "2026-01-02T03:04:05",
                    "timeout": "1h30m",
                    "request_id": "550e8400-e29b-41d4-a716-446655440000",
                    "ports": {8000, 8001},
                    "payload": {"retries": 3},
                }
            }
        )

        dumped = model.model_dump(mode="json")["cfg"]

        assert set(dumped.pop("ports")) == {8000, 8001}
        assert dumped == {
            "path": str(Path("/tmp/example").resolve()),
            "price": "12.50",
            "created_at": "2026-01-02T03:04:05",
            "timeout": "PT1H30M",
            "request_id": "550e8400-e29b-41d4-a716-446655440000",
            "payload": {"retries": 3},
        }

    def test_mapping_validation_is_hermetic_against_ambient_configuration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_selector_var = "APP_ENV"
            api_key: SecretStr = Field()
            endpoint: HttpUrl = Field()

        (tmp_path / ".env").write_text(
            "API_KEY=from-dotfile\nENDPOINT=https://dotfile.example\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        for name, value in {
            "ENV": "../ambient",
            "DOTENV_DIR": str(tmp_path / "missing"),
            "APP_ENV": "../selector-ambient",
            "DOTENV_OVERRIDE": "true",
            "DOTENV_READ_DOTFILES": "true",
            "DOTENV_READ_ENVIRON": "true",
            "DOTENV_LOAD_LOCAL": "true",
            "API_KEY": "from-environ",
            "ENDPOINT": "https://environ.example",
        }.items():
            monkeypatch.setenv(name, value)

        class Model(BaseModel):
            cfg: Config

        model = Model.model_validate(
            {"cfg": {"api_key": "from-mapping", "endpoint": "https://mapping.example/x"}}
        )

        assert model.cfg.api_key.get_secret_value() == "from-mapping"
        assert str(model.cfg.endpoint) == "https://mapping.example/x"
        assert model.cfg.loaded_with() == LoadParams(
            env="dev",
            override=False,
            env_dir=tmp_path,
            read_dotfiles=False,
            read_environ=False,
            load_local=False,
        )


def test_importing_dotenvmodel_does_not_import_pydantic() -> None:
    """The package's own import graph stays free of its optional integration.

    A fresh interpreter is the only way to observe the real import graph: this
    test module imports Pydantic itself.
    """
    code = (
        "import sys\n"
        "import dotenvmodel\n"
        "print('pydantic' in sys.modules, 'pydantic_core' in sys.modules)\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=10
    )

    assert result.stdout.strip() == "False False"
