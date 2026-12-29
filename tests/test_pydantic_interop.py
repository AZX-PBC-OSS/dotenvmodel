"""Behavioural tests for the Pydantic v2 integration of dotenvmodel types.

The integration is optional: Pydantic is a development dependency used only to
prove that ``SecretStr``, the DSN types, and ``DotEnvConfig`` behave as native
``BaseModel`` fields without becoming runtime dependencies of the package.

An assembled multi-config application journey additionally proves the delivered
features compose through the real public entry points: generated documentation,
a hermetic `.env` load inside ``isolated_env()``, and Pydantic embedding with
the same secret masking on every surface.
"""

import gc
import importlib.metadata
import json
import logging
import os
import re
import subprocess
import sys
import weakref
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import TracebackType
from typing import Annotated, Literal, NoReturn
from uuid import UUID

import pytest
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    create_model,
)
from pydantic import Field as PydanticField
from pydantic_core import PydanticSerializationError

from dotenvmodel import (
    BaseDsn,
    DotEnvConfig,
    Field,
    HttpUrl,
    Json,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    ValidatorContext,
    describe_configs,
    generate_env_example,
)
from dotenvmodel._constants import SENSITIVE_MASK
from dotenvmodel.exceptions import (
    DotEnvModelError,
    MissingFieldError,
    UnknownFieldError,
)
from dotenvmodel.exceptions import ValidationError as DotEnvValidationError
from dotenvmodel.loading import LoadParams, read_env_file
from dotenvmodel.testing import isolated_env
from tests.conftest import assert_secret_absent_from_chain


class CustomDsn(BaseDsn):
    """A custom DSN subclass exercising the inherited Pydantic hook."""

    allowed_schemes = ("custom",)


class LibpqOnlyDsn(PostgresDsn):
    """A declarative PostgreSQL DSN without the driver wildcard."""

    allow_driver = False


class HttpsOnlyUrl(HttpUrl):
    """A declarative HTTP URL type accepting only https."""

    allowed_schemes = ("https",)


class GrpcOnlyDsn(BaseDsn):
    """A declarative ``BaseDsn`` subclass declaring only ``allowed_schemes``."""

    allowed_schemes = ("grpc", "grpcs")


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


def _assert_traceback_does_not_retain(error: BaseException, value: object) -> None:
    traceback = error.__traceback__
    while traceback is not None:
        assert all(local is not value for local in traceback.tb_frame.f_locals.values())
        traceback = traceback.tb_next


def _clear_non_library_frames(tb: TracebackType | None) -> None:
    """Clear non-dotenvmodel frames on the outer traceback without touching library frames."""
    while tb is not None:
        module = tb.tb_frame.f_globals.get("__name__", "")
        if module != "dotenvmodel" and not module.startswith("dotenvmodel."):
            tb.tb_frame.clear()
        tb = tb.tb_next


def _assert_serialization_error_does_not_retain(
    trigger: Callable[[list[Callable[[], object]]], None],
) -> PydanticSerializationError:
    """Verify a caught serialization error does not keep tracked objects alive.

    *trigger* constructs the objects under test, appends ``weakref.ref`` handles
    to the list it receives, and triggers the failing dump. Outer caller and
    Pydantic wrapper frames (which hold ``self`` or ``instance`` as method
    arguments) are cleared while every ``dotenvmodel`` frame and the entire
    ``__cause__`` / ``__context__`` chain stay intact across ``gc.collect()``.
    """
    refs: list[Callable[[], object]] = []
    with pytest.raises(PydanticSerializationError) as exc_info:
        trigger(refs)
    error = exc_info.value
    del exc_info, trigger
    _clear_non_library_frames(error.__traceback__.tb_next if error.__traceback__ else None)
    gc.collect()
    assert refs
    assert all(ref() is None for ref in refs)
    return error


def _assert_traceback_omits(error: BaseException, *needles: str) -> None:
    traceback = error.__traceback__
    assert traceback is not None
    while traceback is not None:
        frame_locals = repr(traceback.tb_frame.f_locals)
        for needle in needles:
            assert needle not in frame_locals
        traceback = traceback.tb_next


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
        assert json.loads(model.model_dump_json()) == {
            "key": SENSITIVE_MASK,
            "optional_key": None,
        }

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

    def test_non_string_input_does_not_leak_secret_bytes(self) -> None:
        class Model(BaseModel):
            key: SecretStr

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"key": b"hunter2-from-environb"})

        assert_secret_absent_from_chain(exc_info.value, "hunter2-from-environb")
        assert "hunter2-from-environb" not in exc_info.value.json()
        error_input = exc_info.value.errors()[0]["input"]
        assert not hasattr(error_input, "raw")

    def test_non_string_error_detaches_preexisting_exception_context(self) -> None:
        class Model(BaseModel):
            key: SecretStr

        try:
            raise ValueError("ambient-secret")
        except ValueError:
            with pytest.raises(ValidationError) as exc_info:
                Model.model_validate({"key": b"hunter2-from-environb"})

        error = exc_info.value.errors()[0]
        context = error.get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        assert context_error.__cause__ is None
        assert context_error.__context__ is None

    def test_host_hide_input_in_errors_prevents_outer_validator_plaintext_leak(self) -> None:
        def reject_key(value: SecretStr) -> SecretStr:
            raise ValueError("key was rejected")

        class Model(BaseModel):
            model_config = ConfigDict(hide_input_in_errors=True)
            key: Annotated[SecretStr, AfterValidator(reject_key)]

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"key": "hunter2"})

        assert_secret_absent_from_chain(exc_info.value, "hunter2")
        assert "hunter2" not in exc_info.value.json(include_input=False)
        assert "hunter2" not in repr(exc_info.value.errors(include_input=False))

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

    def test_length_and_strict_constraints_raise_validation_error(self) -> None:
        class Model(BaseModel):
            model_config = ConfigDict(hide_input_in_errors=True)
            password: SecretStr = PydanticField(min_length=8, max_length=16)
            token: Annotated[SecretStr, StringConstraints(min_length=8, max_length=16, strict=True)]

        ok_from_str = Model.model_validate({"password": "long-enough", "token": "valid-token-12"})
        ok_from_instance = Model.model_validate(
            {"password": SecretStr("long-enough"), "token": SecretStr("valid-token-12")}
        )
        assert ok_from_str.password.get_secret_value() == "long-enough"
        assert ok_from_instance.token.get_secret_value() == "valid-token-12"

        # Existing SecretStr instance failing min_length stays masked everywhere.
        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate(
                {"password": SecretStr("pw123"), "token": SecretStr("valid-token-12")}
            )
        assert exc_info.value.errors()[0]["type"] == "too_short"
        assert_secret_absent_from_chain(exc_info.value, "pw123")
        assert "pw123" not in exc_info.value.json()

        # Raw string failing min_length produces too_short and honours host hiding.
        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"password": "pw123", "token": "valid-token-12"})
        assert exc_info.value.errors()[0]["type"] == "too_short"
        assert_secret_absent_from_chain(exc_info.value, "pw123")
        assert "pw123" not in exc_info.value.json(include_input=False)
        assert "pw123" not in repr(exc_info.value.errors(include_input=False))

        # Raw string failing max_length produces too_long.
        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate(
                {"password": "way-too-long-secret-value", "token": "valid-token-12"}
            )
        assert exc_info.value.errors()[0]["type"] == "too_long"
        assert_secret_absent_from_chain(exc_info.value, "way-too-long-secret-value")

        # JSON Schema preserves both password metadata and length bounds.
        props = Model.model_json_schema()["properties"]
        assert props["password"]["format"] == "password"
        assert props["password"]["writeOnly"] is True
        assert props["password"]["minLength"] == 8
        assert props["password"]["maxLength"] == 16
        assert props["token"]["minLength"] == 8
        assert props["token"]["maxLength"] == 16

    def test_embedded_config_enforces_secret_length_and_regex_without_leaking(self) -> None:
        class CredConfig(DotEnvConfig):
            password: SecretStr = Field(min_length=8, regex=r"^[a-z0-9-]+$")

        class Model(BaseModel):
            cfg: CredConfig

        ok = Model.model_validate({"cfg": {"password": "long-enough-1"}})
        assert ok.cfg.password.get_secret_value() == "long-enough-1"

        for bad in ("pw123", "INVALID!PASSWORD"):
            with pytest.raises(ValidationError) as exc_info:
                Model.model_validate({"cfg": {"password": bad}})
            assert_secret_absent_from_chain(exc_info.value, bad)
            assert bad not in exc_info.value.json()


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

    def test_non_string_input_does_not_leak_a_dsn_password(self) -> None:
        class Model(BaseModel):
            dsn: PostgresDsn

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"dsn": b"postgresql://dbuser:supersecret@example.com/db"})

        assert_secret_absent_from_chain(exc_info.value, "supersecret")
        assert "supersecret" not in exc_info.value.json()
        error_input = exc_info.value.errors()[0]["input"]
        assert not hasattr(error_input, "raw")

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

    def test_non_string_error_detaches_preexisting_exception_context(self) -> None:
        class Model(BaseModel):
            dsn: PostgresDsn

        try:
            raise ValueError("ambient-secret")
        except ValueError:
            with pytest.raises(ValidationError) as exc_info:
                Model.model_validate({"dsn": b"postgresql://dbuser:supersecret@example.com/db"})

        error = exc_info.value.errors()[0]
        context = error.get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        assert context_error.__cause__ is None
        assert context_error.__context__ is None

    @pytest.mark.parametrize(
        ("dsn_type", "bad", "expected_message"),
        [
            pytest.param(
                LibpqOnlyDsn,
                "postgresql+asyncpg://dbuser:supersecret@example.com/db",
                "URL scheme must be postgresql or postgres, got: postgresql+asyncpg",
                id="postgres-driver-disabled",
            ),
            pytest.param(
                HttpsOnlyUrl,
                "http://dbuser:supersecret@example.com/v1",
                "URL scheme must be https, got: http",
                id="https-only",
            ),
            pytest.param(
                GrpcOnlyDsn,
                "https://dbuser:supersecret@example.com/svc",
                "URL scheme must be grpc or grpcs, got: https",
                id="base-dsn-custom-schemes",
            ),
        ],
    )
    def test_declarative_subclass_preserves_built_in_diagnostic(
        self, dsn_type: type[BaseDsn], bad: str, expected_message: str
    ) -> None:
        """A declarative subclass keeps its credential-free construction message."""
        model_cls = create_model("DsnModel", dsn=(dsn_type, ...))

        with pytest.raises(ValidationError) as exc_info:
            model_cls.model_validate({"dsn": bad})

        error = exc_info.value.errors()[0]
        assert error["msg"] == f"Value error, {expected_message}"
        assert_secret_absent_from_chain(exc_info.value, "supersecret")
        context = error.get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        assert context_error.__cause__ is None
        assert context_error.__context__ is None

    @pytest.mark.parametrize("as_json", [False, True], ids=["mapping", "json"])
    def test_declarative_collection_elements_preserve_built_in_diagnostic(
        self, as_json: bool
    ) -> None:
        """Collection normalization keeps the element's built-in diagnostic."""

        class Config(DotEnvConfig):
            endpoints: list[LibpqOnlyDsn] = Field(default_factory=list)

        class Model(BaseModel):
            cfg: Config

        expected_message = "URL scheme must be postgresql or postgres, got: postgresql+asyncpg"
        bad = "postgresql+asyncpg://dbuser:collection-s3cr3t@example.com/db"
        payload: dict[str, object] = {"cfg": {"endpoints": [bad]}}

        with pytest.raises(ValidationError) as exc_info:
            if as_json:
                Model.model_validate_json(json.dumps(payload))
            else:
                Model.model_validate(payload)

        assert_secret_absent_from_chain(exc_info.value, "collection-s3cr3t")
        error = exc_info.value.errors()[0]
        assert error["msg"] == f"Value error, {expected_message}"
        context = error.get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        assert context_error.__cause__ is None
        assert context_error.__context__ is None

    @pytest.mark.parametrize(
        "dsn_type",
        [
            pytest.param(HttpUrl, id="builtin-http"),
            pytest.param(PostgresDsn, id="builtin-postgres"),
            pytest.param(LibpqOnlyDsn, id="declarative-postgres"),
        ],
    )
    def test_str_subclass_failure_uses_generic_diagnostic(self, dsn_type: type[BaseDsn]) -> None:
        """Pydantic does not trust construction diagnostics for a string subclass."""

        class ConnectionString(str):
            def __str__(self) -> str:
                return f"rewritten {str.__str__(self)}"

        model_cls = create_model("DsnModel", dsn=(dsn_type, ...))
        scheme = "postgresql" if issubclass(dsn_type, PostgresDsn) else "http"
        bad = ConnectionString(f"{scheme}://dbuser:supersecret@example.com:notaport/db")

        with pytest.raises(ValidationError) as exc_info:
            model_cls.model_validate({"dsn": bad})

        error = exc_info.value.errors()[0]
        assert error["msg"] == f"Value error, Invalid {dsn_type.__name__} value"
        assert not hasattr(error["input"], "raw")
        assert_secret_absent_from_chain(exc_info.value, "supersecret")
        context = error.get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        assert context_error.__cause__ is None
        assert context_error.__context__ is None

    def test_plain_str_subclass_input_is_validated_normally(self) -> None:
        """Distrusting a string subclass's failures does not reject valid input."""

        class ConnectionString(str):
            pass

        model_cls = create_model("DsnModel", dsn=(HttpsOnlyUrl, ...))
        value = ConnectionString("https://dbuser:supersecret@example.com/v1")

        model = model_cls.model_validate({"dsn": value})
        dsn = model.model_dump(mode="python")["dsn"]

        assert isinstance(dsn, HttpsOnlyUrl)
        assert str.__str__(dsn) == value

    def test_self_deleting_hook_is_classified_before_construction(self) -> None:
        """A hook that deletes itself cannot retroactively unlock its own prose."""

        class SelfDeletingDsn(BaseDsn):
            allowed_schemes = ("custom",)

            @classmethod
            def _parse_url(cls, value: str) -> NoReturn:
                delattr(cls, "_parse_url")
                raise ValueError(f"rejected connection string: {value}")

        model_cls = create_model("DsnModel", dsn=(SelfDeletingDsn, ...))

        with pytest.raises(ValidationError) as exc_info:
            model_cls.model_validate({"dsn": "custom://user:supersecret@example.com/db"})

        error = exc_info.value.errors()[0]
        assert error["msg"] == "Value error, Invalid SelfDeletingDsn value"
        assert_secret_absent_from_chain(exc_info.value, "supersecret")

    def test_custom_subclass_type_error_is_redacted_and_reported_as_validation(self) -> None:
        class RejectingDsn(BaseDsn):
            @classmethod
            def _parse_url(cls, value: str) -> NoReturn:
                raise TypeError(f"rejected connection string: {value}")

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
        assert json.loads(model.model_dump_json()) == {"cfg": {"password": None}}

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

    def test_reject_blank_mapping_validation_and_loaded_instance_passthrough(self) -> None:
        class Config(DotEnvConfig):
            token: str = Field(min_length=16, strip=False, reject_blank=True)

        class Model(BaseModel):
            cfg: Config

        # Mapping validation runs the field pipeline, so a blank value fails.
        with pytest.raises(ValidationError, match="reject_blank"):
            Model.model_validate({"cfg": {"token": " " * 16}})

        # `strip=False` keeps valid surrounding whitespace intact.
        model = Model.model_validate({"cfg": {"token": "  padded-valid-token  "}})
        assert model.cfg.token == "  padded-valid-token  "

        # An already-loaded instance skips revalidation entirely.
        loaded = Config.load_from_dict({"TOKEN": "x" * 16})
        assert Model.model_validate({"cfg": loaded}).cfg is loaded

    def test_validation_json_schema_publishes_required_fields_and_forbids_extras(self) -> None:
        class AllDefaultSection(DotEnvConfig):
            host: str = Field(default="localhost")

        class ConfigWithSections(DotEnvConfig):
            defaulted_section: AllDefaultSection = Field()
            optional_section: Section | None = Field(default=None)
            required_optional_section: AllDefaultSection | None = Field(...)

        class Model(BaseModel):
            cfg: FlatConfig
            sections: ConfigWithSections

        schema = Model.model_json_schema(mode="validation")
        flat_schema = schema["properties"]["cfg"]

        assert flat_schema["type"] == "object"
        assert flat_schema["additionalProperties"] is False
        assert set(flat_schema["required"]) == {"api_key", "endpoint", "database_url", "section"}
        assert flat_schema["properties"]["api_key"]["format"] == "password"
        assert flat_schema["properties"]["endpoint"]["format"] == "uri"

        section_schema = flat_schema["properties"]["section"]
        assert section_schema["type"] == "object"
        assert section_schema["additionalProperties"] is False
        assert section_schema["required"] == ["token"]

        sections_schema = schema["properties"]["sections"]
        assert sections_schema["additionalProperties"] is False
        # Non-optional section with all defaults can be omitted; absentable optional
        # section can be omitted; explicitly required optional section cannot.
        assert sections_schema["required"] == ["required_optional_section"]

    def test_serialization_mode_json_schema_describes_the_dumped_object(self) -> None:
        class Color(Enum):
            RED = "red"
            BLUE = "blue"

        class RichDumpConfig(DotEnvConfig):
            port: int = Field(default=8000)
            debug: bool = Field(default=False)
            price: Decimal = Field(default=Decimal("12.50"))
            color: Color = Field(default=Color.RED)
            tags: list[str] = Field(default=["a"])
            api_key: SecretStr = Field(default=SecretStr("secret"))
            endpoint: HttpUrl = Field(default=HttpUrl("https://api.example.com"))
            note: str = Field(default="plain", sensitive=True)
            optional_secret: str | None = Field(default=None, sensitive=True)
            scopes: list[SecretStr] = Field(default_factory=list)
            section: Section = Field(default_factory=Section)
            optional_section: Section | None = Field(default=None)
            sensitive_section: Section | None = Field(default=None, sensitive=True)

        class Model(BaseModel):
            cfg: RichDumpConfig

        full_schema = Model.model_json_schema(mode="serialization")
        schema = full_schema["properties"]["cfg"]
        props = schema["properties"]

        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(RichDumpConfig._fields)
        assert props["port"]["type"] == "integer"
        assert props["debug"]["type"] == "boolean"
        assert props["price"]["type"] == "string"
        assert "$ref" in props["color"]
        assert full_schema["$defs"]["Color"]["enum"] == ["red", "blue"]
        assert props["tags"]["type"] == "array"
        assert props["tags"]["items"]["type"] == "string"
        assert props["api_key"]["type"] == "string"
        assert props["api_key"]["format"] == "password"
        assert props["endpoint"]["type"] == "string"
        assert props["endpoint"]["format"] == "uri"
        assert props["note"]["type"] == "string"
        assert props["scopes"]["type"] == "string"
        assert any(v.get("type") == "string" for v in props["optional_secret"]["anyOf"])
        assert any(v.get("type") == "null" for v in props["optional_secret"]["anyOf"])

        nested = props["section"]
        assert nested["type"] == "object"
        assert nested["additionalProperties"] is False
        assert set(nested["required"]) == {"token", "host"}
        assert nested["properties"]["token"]["type"] == "string"
        assert nested["properties"]["host"]["type"] == "string"

        opt_variants = props["optional_section"]["anyOf"]
        assert any(v.get("type") == "null" for v in opt_variants)
        assert any(v.get("type") == "object" for v in opt_variants)

        sens_variants = props["sensitive_section"]["anyOf"]
        assert any(v.get("type") == "null" for v in sens_variants)
        assert any(v.get("type") == "string" for v in sens_variants)

    @pytest.mark.parametrize(
        ("error", "expected_message"),
        [
            pytest.param(
                MissingFieldError("thing"),
                "Missing required field 'thing' in configuration mapping",
                id="typeless-missing-field",
            ),
            pytest.param(
                UnknownFieldError(env_var_name="FOO"),
                "Unknown field 'FOO' in configuration mapping",
                id="unknown-field",
            ),
        ],
    )
    def test_post_load_error_translates_to_mapping_message(
        self, error: DotEnvValidationError, expected_message: str
    ) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="ok")

            def post_load(self) -> list[DotEnvValidationError] | None:
                return [error]

        class Model(BaseModel):
            cfg: Config

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": {}})

        (error_detail,) = exc_info.value.errors()
        assert error_detail["msg"] == f"Value error, {expected_message}"

    def test_post_load_raised_generic_error_keeps_its_message(self) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="ok")

            def post_load(self) -> None:
                raise DotEnvModelError("boom")

        class Model(BaseModel):
            cfg: Config

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": {}})

        (error_detail,) = exc_info.value.errors()
        assert error_detail["msg"] == "Value error, boom"

    def test_missing_required_field_becomes_a_mapping_validation_error(self) -> None:
        class ExplicitConfig(DotEnvConfig):
            env_prefix = "APP_"
            explicit: str = Field()

        class Model(BaseModel):
            cfg: ExplicitConfig

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": {}})

        message = str(exc_info.value)
        assert "explicit" in message
        assert "configuration mapping" in message
        assert "environment" not in message.lower()
        assert ".env" not in message
        assert "APP_EXPLICIT" not in message

    def test_multiple_missing_fields_report_mapping_errors_without_env_hints(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": {"note": "top-secret-plain"}})

        message = str(exc_info.value)
        for field_name in ("api_key", "endpoint", "database_url", "token"):
            assert field_name in message
        assert "environment" not in message.lower()
        assert ".env" not in message
        assert "API_KEY" not in message
        assert_secret_absent_from_chain(exc_info.value, "top-secret-plain")

    def test_coercion_constraint_and_post_load_errors_omit_env_hints(self) -> None:
        class CheckedConfig(DotEnvConfig):
            env_prefix = "CHK_"
            port: int = Field(ge=1, le=65535)
            max_port: int = Field(default=9000)

            def post_load(self) -> list[DotEnvValidationError] | None:
                if self.port > self.max_port:
                    return [
                        DotEnvValidationError(
                            field_name="port",
                            value=self.port,
                            error_msg="port must not exceed max_port",
                        )
                    ]
                return None

        class Model(BaseModel):
            cfg: CheckedConfig

        for payload, expected_fragment in [
            ({"port": "not-an-int"}, "port"),
            ({"port": 99999}, "le=65535"),
            ({"port": 9500, "max_port": 9000}, "port must not exceed max_port"),
        ]:
            with pytest.raises(ValidationError) as exc_info:
                Model.model_validate({"cfg": payload})

            message = str(exc_info.value)
            assert expected_fragment in message
            assert "environment" not in message.lower()
            assert ".env" not in message
            assert "CHK_PORT" not in message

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

    @pytest.mark.parametrize(
        "input_value",
        ["not-a-config", {**FLAT_INPUT, "bogus": 1}],
        ids=["non-mapping", "unknown-field"],
    )
    def test_input_error_detaches_preexisting_exception_context(self, input_value: object) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        try:
            raise ValueError("ambient-secret")
        except ValueError:
            with pytest.raises(ValidationError) as exc_info:
                Model.model_validate({"cfg": input_value})

        error = exc_info.value.errors()[0]
        context = error.get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        assert context_error.__cause__ is None
        assert context_error.__context__ is None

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

    def test_mapping_error_traceback_does_not_retain_sensitive_values(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": {**FLAT_INPUT, "endpoint": "not-a-url"}})

        context = exc_info.value.errors()[0].get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        _assert_traceback_omits(context_error, "s3cr3t-api-key", "a-plain-secret", "section-secret")

    def test_mapping_normalization_error_does_not_retain_other_sensitive_values(self) -> None:
        class Config(DotEnvConfig):
            scopes: list[SecretStr] = Field(default_factory=list)
            endpoints: list[HttpUrl] = Field(default_factory=list)

        class Model(BaseModel):
            cfg: Config

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate(
                {
                    "cfg": {
                        "scopes": ["valid-scope-secret"],
                        "endpoints": ["http://user:invalid-dsn-secret@example.com:notaport"],
                    }
                }
            )

        context = exc_info.value.errors()[0].get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        _assert_traceback_omits(context_error, "valid-scope-secret")

    def test_nested_normalization_error_does_not_retain_other_sensitive_values(self) -> None:
        class Credentials(DotEnvConfig):
            password: SecretStr = Field()
            endpoints: list[HttpUrl] = Field()

        class Config(DotEnvConfig):
            credentials: Credentials = Field()

        class Model(BaseModel):
            cfg: Config

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate(
                {
                    "cfg": {
                        "credentials": {
                            "password": "valid-nested-secret",
                            "endpoints": ["http://user:invalid-dsn-secret@example.com:notaport"],
                        }
                    }
                }
            )

        context = exc_info.value.errors()[0].get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        _assert_traceback_omits(context_error, "valid-nested-secret")

    def test_collection_normalization_error_does_not_retain_earlier_sensitive_items(
        self,
    ) -> None:
        class Config(DotEnvConfig):
            scopes: list[list[SecretStr]] = Field()

        class Model(BaseModel):
            cfg: Config

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": {"scopes": [["valid-scope-secret"], [b"invalid-scope"]]}})

        context = exc_info.value.errors()[0].get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        _assert_traceback_omits(context_error, "valid-scope-secret")

    def test_cyclic_section_schema_generation_terminates(self) -> None:
        class Model(BaseModel):
            cfg: _CyclicSectionA

        properties = Model.model_json_schema()["properties"]["cfg"]["properties"]

        assert "child" in properties
        assert properties["child"]["type"] == "object"
        assert properties["child"]["properties"]["parent"]["type"] == "object"

    def test_collection_of_secrets_and_dsns_accepts_json_string_arrays_safely(self) -> None:
        class RejectingDsn(BaseDsn):
            @classmethod
            def _parse_url(cls, value: str) -> NoReturn:
                raise ValueError(f"rejected connection string: {value}")

        class NestedSecrets(DotEnvConfig):
            tokens: list[SecretStr] = Field(default_factory=list)

        class SecretCollectionConfig(DotEnvConfig):
            scopes: list[SecretStr] = Field(default_factory=list)
            endpoints: dict[str, HttpUrl] = Field(default_factory=dict)
            custom_dsns: list[RejectingDsn] = Field(default_factory=list)
            nested: NestedSecrets = Field(default_factory=NestedSecrets)

        class Model(BaseModel):
            cfg: SecretCollectionConfig

        from_mapping = Model.model_validate(
            {
                "cfg": {
                    "scopes": ["scope-a", "scope-b"],
                    "endpoints": {"api": "https://api.example.com/v1"},
                    "nested": {"tokens": ["nested-a"]},
                }
            }
        )
        assert [s.get_secret_value() for s in from_mapping.cfg.scopes] == ["scope-a", "scope-b"]
        assert isinstance(from_mapping.cfg.endpoints["api"], HttpUrl)
        assert [t.get_secret_value() for t in from_mapping.cfg.nested.tokens] == ["nested-a"]

        from_json = Model.model_validate_json(
            json.dumps(
                {
                    "cfg": {
                        "scopes": ["json-a", "json-b"],
                        "endpoints": {"api": "https://api.example.com/v2"},
                        "nested": {"tokens": ["nested-json"]},
                    }
                }
            )
        )
        assert [s.get_secret_value() for s in from_json.cfg.scopes] == ["json-a", "json-b"]
        assert str(from_json.cfg.endpoints["api"]) == "https://api.example.com/v2"
        assert [t.get_secret_value() for t in from_json.cfg.nested.tokens] == ["nested-json"]

        # Invalid elements never leak secrets and always detach pre-existing context.
        for bad_payload, secret in [
            ({"scopes": [b"raw-secret-bytes"]}, "raw-secret-bytes"),
            (
                {"custom_dsns": ["custom://user:custom-dsn-secret@example.com/db"]},
                "custom-dsn-secret",
            ),
            (
                {"endpoints": {"api": "http://user:dsn-secret@example.com:notaport/v1"}},
                "dsn-secret",
            ),
        ]:
            try:
                raise ValueError("ambient-secret")
            except ValueError:
                with pytest.raises(ValidationError) as exc_info:
                    Model.model_validate({"cfg": bad_payload})

            assert_secret_absent_from_chain(exc_info.value, secret, "ambient-secret")
            assert secret not in exc_info.value.json()
            err = exc_info.value.errors()[0]
            ctx = err.get("ctx")
            assert isinstance(ctx, dict)
            ctx_err = ctx.get("error")
            assert isinstance(ctx_err, ValueError)
            assert ctx_err.__cause__ is None
            assert ctx_err.__context__ is None

    def test_set_frozenset_and_tuple_round_trip_through_json(self) -> None:
        class CollectionConfig(DotEnvConfig):
            ports: set[int] = Field()
            tags: frozenset[str] = Field()
            coords: tuple[int, int] = Field()
            labels: tuple[str, ...] = Field(default=())
            empty_tuple: tuple[()] = Field(default=())

        class Model(BaseModel):
            cfg: CollectionConfig

        initial = Model.model_validate(
            {
                "cfg": {
                    "ports": [8000, 8001, 8000],
                    "tags": ["alpha", "beta"],
                    "coords": [10, 20],
                    "labels": ["one", "two"],
                    "empty_tuple": [],
                }
            }
        )
        assert initial.cfg.ports == {8000, 8001}
        assert initial.cfg.tags == frozenset({"alpha", "beta"})
        assert initial.cfg.coords == (10, 20)
        assert initial.cfg.labels == ("one", "two")
        assert initial.cfg.empty_tuple == ()

        round_tripped = Model.model_validate_json(initial.model_dump_json())
        assert round_tripped.cfg.ports == {8000, 8001}
        assert round_tripped.cfg.tags == frozenset({"alpha", "beta"})
        assert round_tripped.cfg.coords == (10, 20)
        assert round_tripped.cfg.labels == ("one", "two")
        assert round_tripped.cfg.empty_tuple == ()

        # Wrong-arity fixed-length tuple is rejected cleanly.
        with pytest.raises(ValidationError, match="declared with 2 element"):
            Model.model_validate_json(
                json.dumps({"cfg": {"ports": [8000], "tags": ["a"], "coords": [10]}})
            )

        # Bool elements inside an int set are rejected rather than collapsing into 1.
        with pytest.raises(ValidationError, match="bool is not a valid"):
            Model.model_validate({"cfg": {"ports": [1, True], "tags": ["a"], "coords": [1, 2]}})

        # Unhashable elements inside a set/frozenset produce a ValidationError.
        with pytest.raises(ValidationError, match="hashable"):
            Model.model_validate({"cfg": {"ports": [[1]], "tags": ["a"], "coords": [1, 2]}})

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


class DeploymentTarget(Enum):
    """An enum whose member values are secret material inside a sensitive section."""

    PROD = "deployment-secret"


type SecretLiteralCycle = Literal["recursive-secret"] | list[SecretLiteralCycle]


class SectionSecrets(DotEnvConfig):
    """A section whose whole value a sensitive mount keeps out of JSON and schemas."""

    username: str = Field(default="admin")
    deployment: DeploymentTarget = Field(default=DeploymentTarget.PROD)
    tier: Literal["tier-secret"] = Field(default="tier-secret")


SECTION_SECRETS_JSON = {
    "username": "admin",
    "deployment": "deployment-secret",
    "tier": "tier-secret",
}


class SectionMounts(DotEnvConfig):
    """One section class mounted both sensitively and publicly on one config."""

    secret: SectionSecrets = Field(default_factory=SectionSecrets, sensitive=True)
    public: SectionSecrets = Field(default_factory=SectionSecrets)


class TestNestedSensitiveSectionInterop:
    """A ``Field(sensitive=True)`` mount governs schemas and extracted child dumps."""

    def test_validation_schema_redacts_members_inside_a_sensitive_section(self) -> None:
        class Host(BaseModel):
            cfg: SectionMounts

        schema = Host.model_json_schema(mode="validation")
        properties = schema["properties"]["cfg"]["properties"]

        # The sensitive branch publishes neither a member value nor a reference
        # that would resolve to one.
        assert "deployment-secret" not in json.dumps(properties["secret"])
        assert "tier-secret" not in json.dumps(properties["secret"])
        assert "$ref" not in json.dumps(properties["secret"])

        # The public sibling of the same class keeps its value-bearing schema.
        assert "deployment-secret" in json.dumps(schema)
        assert properties["public"]["properties"]["tier"]["const"] == "tier-secret"

    def test_validation_schema_redacts_members_below_a_multi_level_sensitive_section(self) -> None:
        class Nested(DotEnvConfig):
            secrets: SectionSecrets = Field(default_factory=SectionSecrets)

        class App(DotEnvConfig):
            wrapper: Nested = Field(default_factory=Nested, sensitive=True)

        class Host(BaseModel):
            cfg: App

        schema = Host.model_json_schema(mode="validation")
        published = json.dumps(schema)

        # Nothing else references the enum, so no part of the schema carries a
        # member value either.
        assert "deployment-secret" not in published
        assert "tier-secret" not in published

    def test_validation_schema_redacts_members_of_an_optional_choice(self) -> None:
        class Choices(DotEnvConfig):
            deployment: DeploymentTarget | None = Field(default=None)

        class App(DotEnvConfig):
            choices: Choices = Field(default_factory=Choices, sensitive=True)

        class Host(BaseModel):
            cfg: App

        published = json.dumps(Host.model_json_schema(mode="validation"))

        assert "deployment-secret" not in published

    def test_validation_schema_redacts_members_of_a_recursive_alias(self) -> None:
        class Choices(DotEnvConfig):
            deployment: SecretLiteralCycle = Field()

        class App(DotEnvConfig):
            choices: Choices = Field(default_factory=Choices, sensitive=True)

        class Host(BaseModel):
            cfg: App

        published = json.dumps(Host.model_json_schema(mode="validation"))

        assert "recursive-secret" not in published

    def test_parent_host_masks_a_sensitive_section_as_a_whole(self) -> None:
        class Host(BaseModel):
            cfg: SectionMounts

        host = Host.model_validate({"cfg": SectionMounts.load_from_dict({})})

        python_dump = host.model_dump(mode="python")
        assert python_dump["cfg"]["secret"]["tier"] == "tier-secret"
        assert python_dump["cfg"]["secret"]["deployment"] == DeploymentTarget.PROD
        assert python_dump["cfg"]["public"]["tier"] == "tier-secret"

        json_dump = host.model_dump(mode="json")
        assert json_dump["cfg"]["secret"] == SENSITIVE_MASK
        assert json_dump["cfg"]["public"] == SECTION_SECRETS_JSON
        assert json.loads(host.model_dump_json())["cfg"]["secret"] == SENSITIVE_MASK

        properties = Host.model_json_schema(mode="serialization")["properties"]["cfg"]["properties"]
        assert properties["secret"]["type"] == "string"
        assert properties["public"]["type"] == "object"

    def test_inactive_optional_sensitive_section_remains_null(self) -> None:
        class OptionalMounts(DotEnvConfig):
            secret: SectionSecrets | None = Field(default=None, sensitive=True)

        class Host(BaseModel):
            cfg: OptionalMounts

        host = Host.model_validate({"cfg": {}})

        assert host.model_dump(mode="python") == {"cfg": {"secret": None}}
        assert host.model_dump(mode="json") == {"cfg": {"secret": None}}
        assert json.loads(host.model_dump_json()) == {"cfg": {"secret": None}}

    def test_extracted_sensitive_section_fails_closed_in_json_mode(self) -> None:
        class DirectHost(BaseModel):
            cfg: SectionSecrets

        child = SectionMounts.load_from_dict({}).secret
        direct = DirectHost.model_validate({"cfg": child})

        python_dump = direct.model_dump(mode="python")
        assert python_dump["cfg"]["tier"] == "tier-secret"
        assert python_dump["cfg"]["deployment"] == DeploymentTarget.PROD

        adapter = TypeAdapter(SectionSecrets)

        def _make_trigger(
            mode: Literal["dict", "json", "adapter"],
        ) -> Callable[[list[Callable[[], object]]], None]:
            def _run(refs: list[Callable[[], object]]) -> None:
                loaded = SectionMounts.load_from_dict({})
                extracted = loaded.secret
                host = DirectHost.model_validate({"cfg": extracted})
                refs.extend((weakref.ref(loaded), weakref.ref(extracted), weakref.ref(host)))
                try:
                    if mode == "dict":
                        host.model_dump(mode="json")
                    elif mode == "json":
                        host.model_dump_json()
                    else:
                        adapter.dump_json(extracted)
                finally:
                    del loaded, extracted, host

            return _run

        for mode in ("dict", "json", "adapter"):
            error = _assert_serialization_error_does_not_retain(_make_trigger(mode))
            assert isinstance(error, ValueError)
            assert_secret_absent_from_chain(error, "tier-secret", "deployment-secret")
            assert "SectionSecrets" in str(error)
            assert "Python mode" in str(error)

    def test_grafted_sensitive_section_fails_closed_in_json_mode(self) -> None:
        class OtherConfig(DotEnvConfig):
            creds: SectionSecrets = Field(default_factory=SectionSecrets)

        class OtherHost(BaseModel):
            cfg: OtherConfig

        app = SectionMounts.load_from_dict({})
        other = OtherConfig.load_from_dict({})
        other.creds = app.secret

        host = OtherHost.model_validate({"cfg": other})
        python_dump = host.model_dump(mode="python")
        assert python_dump["cfg"]["creds"]["tier"] == "tier-secret"
        assert python_dump["cfg"]["creds"]["deployment"] == DeploymentTarget.PROD

        def _make_grafted_trigger(
            mode: Literal["dict", "json"],
        ) -> Callable[[list[Callable[[], object]]], None]:
            def _run(refs: list[Callable[[], object]]) -> None:
                loaded = SectionMounts.load_from_dict({})
                extracted = loaded.secret
                receiver = OtherConfig.load_from_dict({})
                receiver.creds = extracted
                grafted_host = OtherHost.model_validate({"cfg": receiver})
                refs.extend(
                    (
                        weakref.ref(loaded),
                        weakref.ref(extracted),
                        weakref.ref(receiver),
                        weakref.ref(grafted_host),
                    )
                )
                try:
                    if mode == "dict":
                        grafted_host.model_dump(mode="json")
                    else:
                        grafted_host.model_dump_json()
                finally:
                    del loaded, extracted, receiver, grafted_host

            return _run

        for mode in ("dict", "json"):
            error = _assert_serialization_error_does_not_retain(_make_grafted_trigger(mode))
            assert_secret_absent_from_chain(error, "tier-secret", "deployment-secret")

        # The same host still serializes a section that was never extracted from
        # a sensitive mount, so the guard keys on provenance rather than class.
        plain = OtherHost.model_validate({"cfg": OtherConfig.load_from_dict({})})
        assert json.loads(plain.model_dump_json())["cfg"]["creds"] == SECTION_SECRETS_JSON

    def test_post_load_replacements_of_a_sensitive_section_fail_closed_when_extracted(
        self,
    ) -> None:
        class App(DotEnvConfig):
            secret: SectionSecrets = Field(default_factory=SectionSecrets, sensitive=True)

            def post_load(self) -> None:
                self.secret = SectionSecrets.load_from_dict({})

        app = App.load_from_dict({})
        children = (app.secret, app.with_overrides({}).secret)

        for child in children:
            with pytest.raises(PydanticSerializationError):
                TypeAdapter(SectionSecrets).dump_json(child)

    def test_post_load_replacement_below_a_public_section_fails_closed_when_extracted(
        self,
    ) -> None:
        class Wrapper(DotEnvConfig):
            secret: SectionSecrets = Field(default_factory=SectionSecrets, sensitive=True)

        class App(DotEnvConfig):
            wrapper: Wrapper = Field(default_factory=Wrapper)

            def post_load(self) -> None:
                self.wrapper.secret = SectionSecrets.load_from_dict({})

        app = App.load_from_dict({})
        children = [app.wrapper.secret, app.with_overrides({}).wrapper.secret]
        app.reload(read_dotfiles=False, read_environ=False)
        children.append(app.wrapper.secret)

        for child in children:
            with pytest.raises(PydanticSerializationError) as exc_info:
                TypeAdapter(SectionSecrets).dump_json(child)
            assert_secret_absent_from_chain(exc_info.value, "tier-secret", "deployment-secret")
            assert repr(child) == (
                "SectionSecrets(username='**********', deployment='**********', tier='**********')"
            )
            assert set(child.iter_sensitive_values()) == {
                "admin",
                "deployment-secret",
                "tier-secret",
            }

    def test_post_load_shared_child_is_tightened_by_a_later_sensitive_mount(self) -> None:
        class App(DotEnvConfig):
            public: SectionSecrets = Field(default_factory=SectionSecrets)
            secret: SectionSecrets = Field(default_factory=SectionSecrets, sensitive=True)

            def post_load(self) -> None:
                shared = SectionSecrets.load_from_dict({})
                self.public = shared
                self.secret = shared

        app = App.load_from_dict({})

        assert app.public is app.secret
        with pytest.raises(PydanticSerializationError) as exc_info:
            TypeAdapter(SectionSecrets).dump_json(app.public)
        assert_secret_absent_from_chain(exc_info.value, "tier-secret", "deployment-secret")

    def test_standalone_and_public_sections_serialize_to_json_objects(self) -> None:
        standalone = SectionSecrets.load_from_dict({})
        public_child = SectionMounts.load_from_dict({}).public

        assert json.loads(TypeAdapter(SectionSecrets).dump_json(standalone)) == SECTION_SECRETS_JSON
        assert json.loads(TypeAdapter(SectionSecrets).dump_json(public_child)) == (
            SECTION_SECRETS_JSON
        )
        schema = TypeAdapter(SectionSecrets).json_schema(mode="validation")
        assert schema["properties"]["tier"]["const"] == "tier-secret"
        assert schema["$defs"]["DeploymentTarget"]["enum"] == ["deployment-secret"]


class TestLoadedInstanceRequirement:
    """An embedded config instance must be loaded, and never echoed when it is not."""

    def test_unloaded_root_instance_is_rejected_without_echoing_its_values(self) -> None:
        class Config(DotEnvConfig):
            api_key: str = Field()
            port: int = Field(default=8000)

        class Model(BaseModel):
            cfg: Config

        # A bare instance holds unpopulated placeholders; a value assigned by
        # hand stays on an instance that was never loaded.
        unloaded = Config()
        unloaded.api_key = "sk-live-example"

        try:
            raise ValueError("ambient-secret")
        except ValueError:
            with pytest.raises(ValidationError) as exc_info:
                Model.model_validate({"cfg": unloaded})

        message = str(exc_info.value)
        assert "Config instance is not loaded" in message
        assert "Config.load()" in message
        assert "Config.load_from_dict()" in message
        assert "configuration mapping" in message
        assert_secret_absent_from_chain(exc_info.value, "sk-live-example", "ambient-secret")
        error = exc_info.value.errors()[0]
        context = error.get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        assert context_error.__cause__ is None
        assert context_error.__context__ is None
        _assert_traceback_does_not_retain(context_error, unloaded)
        error_input = error["input"]
        assert repr(error_input) == "<redacted config instance>"
        assert not hasattr(error_input, "raw")
        assert "sk-live-example" not in exc_info.value.json()

    def test_unloaded_instance_is_redacted_across_config_union_branches(self) -> None:
        class Primary(DotEnvConfig):
            api_key: str = Field(default="")

        class Secondary(DotEnvConfig):
            port: int = Field(default=1)

        class Model(BaseModel):
            cfg: Primary | Secondary

        unloaded = Primary()
        unloaded.api_key = "union-secret"

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": unloaded})

        assert_secret_absent_from_chain(exc_info.value, "union-secret")
        assert "union-secret" not in exc_info.value.json()
        errors = exc_info.value.errors()
        assert len(errors) == 2
        for error in errors:
            context = error.get("ctx")
            assert isinstance(context, dict)
            context_error = context.get("error")
            assert isinstance(context_error, ValueError)
            _assert_traceback_does_not_retain(context_error, unloaded)
            error_input = error["input"]
            assert repr(error_input) == "<redacted config instance>"
            assert not hasattr(error_input, "raw")

    def test_loaded_instance_is_accepted_across_config_union_branches(self) -> None:
        class Primary(DotEnvConfig):
            name: str = Field(default="primary")

        class Secondary(DotEnvConfig):
            port: int = Field(default=1)

        class Model(BaseModel):
            cfg: Primary | Secondary

        loaded = Secondary.load_from_dict({"PORT": "9000"})

        model = Model.model_validate({"cfg": loaded})

        assert isinstance(model.cfg, Secondary)
        assert model.cfg is loaded
        assert model.cfg.port == 9000

    def test_host_hide_input_in_errors_covers_mixed_union_branches(self) -> None:
        class Config(DotEnvConfig):
            api_key: str = Field(default="")

        class Model(BaseModel):
            model_config = ConfigDict(hide_input_in_errors=True)
            cfg: Config | int

        unloaded = Config()
        unloaded.api_key = "mixed-union-secret"

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": unloaded})

        assert_secret_absent_from_chain(exc_info.value, "mixed-union-secret")
        assert "mixed-union-secret" not in exc_info.value.json(include_input=False)
        assert "mixed-union-secret" not in repr(exc_info.value.errors(include_input=False))

    def test_unloaded_nested_section_is_rejected_with_its_dotted_path(self) -> None:
        class Telemetry(DotEnvConfig):
            endpoint: str = Field(default="http://localhost:4317")

        class Platform(DotEnvConfig):
            telemetry: Telemetry = Field(default_factory=Telemetry)

        class Config(DotEnvConfig):
            api_key: str = Field()
            platform: Platform = Field(default_factory=Platform)

        class Model(BaseModel):
            cfg: Config

        loaded = Config.load_from_dict({"api_key": "sk-live-example"})
        unloaded_section = Telemetry()
        loaded.platform.telemetry = unloaded_section

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": loaded})

        message = str(exc_info.value)
        assert "Config nested section 'platform.telemetry' is not loaded" in message
        assert "load it before passing it to Pydantic" in message
        # The rejected root held a plaintext secret in a plain `str` field, which
        # its own repr renders verbatim.
        assert_secret_absent_from_chain(exc_info.value, "sk-live-example")
        context = exc_info.value.errors()[0].get("ctx")
        assert isinstance(context, dict)
        context_error = context.get("error")
        assert isinstance(context_error, ValueError)
        _assert_traceback_does_not_retain(context_error, loaded)
        _assert_traceback_does_not_retain(context_error, unloaded_section)
        error_input = exc_info.value.errors()[0]["input"]
        assert repr(error_input) == "<redacted config instance>"
        assert not hasattr(error_input, "raw")
        assert "sk-live-example" not in exc_info.value.json()

    def test_unloaded_optional_section_instance_is_rejected(self) -> None:
        class Cache(DotEnvConfig):
            host: str = Field(default="localhost")

        class Config(DotEnvConfig):
            cache: Cache | None = Field(default=None)

        class Model(BaseModel):
            cfg: Config

        loaded = Config.load_from_dict({})
        assert loaded.cache is None
        loaded.cache = Cache()

        with pytest.raises(ValidationError, match="nested section 'cache' is not loaded"):
            Model.model_validate({"cfg": loaded})

    def test_optional_none_and_non_section_values_are_not_walked(self) -> None:
        class Cache(DotEnvConfig):
            host: str = Field(default="localhost")

        class Config(DotEnvConfig):
            labels: dict[str, str] = Field(default_factory=dict)
            cache: Cache | None = Field(default=None)

        class Model(BaseModel):
            cfg: Config

        inactive = Model.model_validate({"cfg": {"labels": {"team": "core"}}}).cfg
        assert inactive.cache is None
        assert inactive.labels == {"team": "core"}

        # A dict-valued leaf is not a nested section: it is neither walked nor
        # mistaken for an unloaded section instance.
        assert Model.model_validate({"cfg": inactive}).cfg is inactive

        # Post-load mutation is otherwise outside this boundary's remit. A
        # non-section value in a declared section slot is skipped, not rejected.
        inactive.cache = {"host": "cache.internal"}  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        assert Model.model_validate({"cfg": inactive}).cfg is inactive

    def test_a_field_named_is_loaded_does_not_decide_the_loaded_state(self) -> None:
        class Config(DotEnvConfig):
            is_loaded: bool = Field(default=False)  # pyright: ignore[reportIncompatibleMethodOverride]
            port: int = Field(default=1)

        class Model(BaseModel):
            cfg: Config

        loaded = Config.load_from_dict({})
        assert loaded.is_loaded is False
        assert Model.model_validate({"cfg": loaded}).cfg is loaded

        unloaded = Config()
        # The shadowing field claims a loaded instance; the load state is separate.
        unloaded.is_loaded = True

        with pytest.raises(ValidationError, match="Config instance is not loaded"):
            Model.model_validate({"cfg": unloaded})

    def test_nested_section_field_named_is_loaded_does_not_decide_loaded_state(self) -> None:
        class SectionWithShadowingField(DotEnvConfig):
            is_loaded: bool = Field(default=False)  # pyright: ignore[reportIncompatibleMethodOverride]

        class Config(DotEnvConfig):
            section: SectionWithShadowingField = Field(default_factory=SectionWithShadowingField)

        class Model(BaseModel):
            cfg: Config

        loaded = Config.load_from_dict({})
        assert loaded.section.is_loaded is False
        model = Model.model_validate({"cfg": loaded})
        assert model.cfg is loaded
        assert model.cfg.section is loaded.section

        unloaded = SectionWithShadowingField()
        unloaded.is_loaded = True
        loaded.section = unloaded

        with pytest.raises(ValidationError, match="nested section 'section' is not loaded"):
            Model.model_validate({"cfg": loaded})

    def test_self_referential_section_graph_terminates(self) -> None:
        class Node(DotEnvConfig):
            name: str = Field(default="node")

        class Branch(Node):
            child: Node | None = Field(default=None)

        class Model(BaseModel):
            cfg: Branch

        # A section annotated with a base class can hold a subclass that declares
        # that same section, so a loaded graph can legitimately reference itself.
        branch = Branch.load_from_dict({})
        branch.child = branch

        assert Model.model_validate({"cfg": branch}).cfg is branch

    def test_loaded_instance_passes_through_by_identity_without_reloading(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        post_load_calls: list[int] = []

        class Config(DotEnvConfig):
            env_prefix = "PYD_LOADED_IDENTITY_"
            port: int = Field(default=1)

            def post_load(self) -> None:
                post_load_calls.append(self.port)

        class Model(BaseModel):
            cfg: Config

        monkeypatch.delenv("PYD_LOADED_IDENTITY_PORT", raising=False)
        config = Config.load(read_dotfiles=False)
        assert post_load_calls == [1]

        # A reload during validation would pick up this value and run the hook again.
        monkeypatch.setenv("PYD_LOADED_IDENTITY_PORT", "9")

        assert Model.model_validate({"cfg": config}).cfg is config
        assert config.port == 1
        assert post_load_calls == [1]

    def test_mapping_with_a_bare_nested_instance_is_rejected_without_echoing_values(self) -> None:
        class Model(BaseModel):
            cfg: FlatConfig

        with pytest.raises(ValidationError) as exc_info:
            Model.model_validate({"cfg": {**FLAT_INPUT, "section": Section()}})

        message = str(exc_info.value)
        assert "override for nested section 'section'" in message
        assert "must be a mapping of field names, got Section" in message
        assert_secret_absent_from_chain(
            exc_info.value, "s3cr3t-api-key", "a-plain-secret", "section-secret"
        )
        error_input = exc_info.value.errors()[0]["input"]
        assert repr(error_input) == "<redacted config mapping>"
        assert not hasattr(error_input, "raw")
        assert "s3cr3t-api-key" not in exc_info.value.json()


class ObservabilitySettings(DotEnvConfig):
    """Nested section both roots of the deployment share.

    One collector receives every service's spans, so both config roots nest
    this same class and the generated template publishes its variables once.
    The descriptions carry markup specials on purpose so the assembled
    journey exercises output escaping.
    """

    env_prefix = "OBS_"
    log_level: str = Field(
        default="info",
        choices=["debug", "info", "warning", "error"],
        description="Maximum level logged; debug < info < warning",
    )
    otlp_endpoint: HttpUrl = Field(
        default=HttpUrl("http://localhost:4318"),
        description="Collector endpoint for spans & traces",
    )


def _cap_pool_size(value: int, ctx: ValidatorContext) -> int:
    """Cap the pool size: a realistic `Field(validator=...)` normalization hook."""
    return min(value, 64)


class AppDatabase(DotEnvConfig):
    """Nested section: the application's database topology."""

    env_prefix = "APP_DB_"
    url: PostgresDsn = Field(description="Primary database connection")
    pool_size: int = Field(default=10, ge=1, validator=_cap_pool_size)


class AppConfig(DotEnvConfig):
    """The web application's configuration root.

    Shares the release channel, the alert webhook (as the worker's fallback),
    and the observability section with `WorkerConfig`, the way one product's
    services do.
    """

    env_prefix = "APP_"
    service_name: str = Field(description="Service identity", example="payments-service")
    secret_key: SecretStr = Field(default=SecretStr("generated-in-prod"))
    release_channel: str = Field(description="Deployment release channel", alias="RELEASE_CHANNEL")
    alert_webhook: HttpUrl = Field(
        default=HttpUrl("https://hooks.example.com/alert"), alias="APP_ALERT_WEBHOOK"
    )
    dashboard_url: HttpUrl = Field(default=HttpUrl("https://dashboard.example.com"))
    announce_webhook: str = Field(
        default="internal-webhook-token",
        sensitive=True,
        example="https://hooks.example.com/announce",
    )
    database: AppDatabase = Field(default_factory=AppDatabase)
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)


class WorkerConfig(DotEnvConfig):
    """A second config root: the deployment's background worker."""

    env_prefix = "WORKER_"
    worker_id: str = Field(example="worker-01")
    queue_name: str = Field(default="tasks")
    release_channel: str | None = Field(default=None, alias="RELEASE_CHANNEL")
    alert_webhook: HttpUrl | None = Field(
        default=None, alias=("WORKER_ALERT_WEBHOOK", "APP_ALERT_WEBHOOK")
    )
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)


# What a real deployment of the app above writes into its `.env`: the
# required values the template publishes empty, live secrets for every
# masked placeholder, and the values this deployment overrides.
DEPLOYMENT = {
    "APP_SERVICE_NAME": "payments",
    "APP_SECRET_KEY": "live-secret-value",
    "APP_ANNOUNCE_WEBHOOK": "live-webhook-token",
    "APP_DB_URL": "postgresql://dbuser:dbpass@db.example.com:5432/app",
    "APP_DB_POOL_SIZE": "128",
    "WORKER_WORKER_ID": "worker-07",
    "WORKER_QUEUE_NAME": "events",
    "RELEASE_CHANNEL": "stable",
}
DEPLOYED_DSN = DEPLOYMENT["APP_DB_URL"]

# What a developer's or CI shell has exported while the deployment loads.
_AMBIENT_POLLUTION = {
    "ENV": "production",
    "DOTENV_OVERRIDE": "true",
    "APP_SERVICE_NAME": "from-ambient-shell",
    "WORKER_QUEUE_NAME": "from-ambient-shell",
}


class RuntimeSnapshot(BaseModel):
    """The deployment's two config roots embedded as Pydantic model fields."""

    app: AppConfig
    worker: WorkerConfig


@dataclass(frozen=True)
class _DeployedApp:
    """What one assembled deployment produced: its docs plus loaded configs."""

    template: str
    compact_template: str
    guides: str
    read_values: Mapping[str, str]
    read_warnings: list[logging.LogRecord]
    environ_inside_isolation: frozenset[str]
    app: AppConfig
    worker: WorkerConfig


_TEMPLATE_ASSIGNMENT = re.compile(r"# ([A-Z][A-Z0-9_]*)=(.*)")


def _populate_env_file(template: str, deployment: Mapping[str, str]) -> str:
    """Activate the generated template's assignment lines as a real `.env`.

    The act the deduplication contract promises: an operator copies the
    template to `.env` and fills in the deployment's values. Every published
    assignment is activated — required lines and masked placeholders take the
    deployment's value, commented defaults come alive — so any variable the
    template published twice would land twice here and warn on read-back.
    An assignment left empty by the template and not in *deployment* stays
    unset: the file cannot express None.
    """
    lines: list[str] = []
    for line in template.splitlines():
        assignment = _TEMPLATE_ASSIGNMENT.fullmatch(line)
        if assignment is None:
            continue
        name, placeholder = assignment.groups()
        value = deployment.get(name, placeholder)
        if not value and name not in deployment:
            continue
        lines.append(f"{name}={value}")
    return "\n".join(lines) + "\n"


@pytest.fixture
def deployed_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> _DeployedApp:
    """Document, deploy, and load one multi-config application end to end.

    The shared act behind the assembled-journey tests: generate the combined
    `.env.example` (full and compact) and Markdown guides, populate a real
    `.env` from the generated template, pollute the shell the way a
    developer's environment would, and load both config roots inside
    `isolated_env()`. Nothing here is doubled: real files, real process
    environment, real loads.
    """
    env_example_path = tmp_path / ".env.example"
    generate_env_example(
        [AppConfig, WorkerConfig],
        output=env_example_path,
        line_ending="\n",
        group_by_section=True,
        comment_required=True,
        include_validators=False,
    )
    template = env_example_path.read_text(encoding="utf-8")
    compact_template = generate_env_example(
        [AppConfig, WorkerConfig],
        line_ending="\n",
        group_by_section=True,
        comment_required=True,
        include_validators=False,
        include_descriptions=False,
        include_examples=False,
    )
    guides = describe_configs(
        [AppConfig, WorkerConfig],
        output_format="markdown",
        line_ending="\n",
        heading_level=3,
        group_by_section=True,
        include_validators=False,
    )

    (tmp_path / ".env").write_text(_populate_env_file(template, DEPLOYMENT), encoding="utf-8")

    for name, value in _AMBIENT_POLLUTION.items():
        monkeypatch.setenv(name, value)

    with isolated_env(
        AppConfig,
        WorkerConfig,
        read_dotfiles=True,
        env={"WORKER_QUEUE_NAME": "from-deploy-override"},
    ):
        environ_inside_isolation = frozenset(os.environ)
        app = AppConfig.load(env_dir=tmp_path)
        worker = WorkerConfig.load(env_dir=tmp_path)

    # Reading back the populated file is the last act, so the captured
    # window holds only this read's records, not the loads' above.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        read_layer = read_env_file(tmp_path / ".env")
    read_warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]

    return _DeployedApp(
        template,
        compact_template,
        guides,
        read_layer.values,
        read_warnings,
        environ_inside_isolation,
        app,
        worker,
    )


class TestAssembledApplicationJourney:
    """One realistic multi-config deployment through every delivered feature.

    The `deployed_app` fixture performs the real composition — generated
    documentation, a real `.env` load inside `isolated_env()`, Pydantic
    embedding — and each test asserts one phase's observable contract.
    """

    def test_env_example_template_publishes_examples_and_masks_secrets(
        self, deployed_app: _DeployedApp
    ) -> None:
        template = deployed_app.template

        # The deployment may only set names the generated schema publishes.
        for name in DEPLOYMENT:
            assert name in template

        # Declared examples drive comment hints; commented required lines stay
        # unset; secret defaults stay masked.
        assert "# Example: APP_SERVICE_NAME=payments-service" in template
        assert "\n# APP_SERVICE_NAME=\n" in template
        assert "\n# APP_DB_URL=\n" in template
        assert "# APP_SECRET_KEY=your_secret_here" in template
        assert "# APP_ANNOUNCE_WEBHOOK=https://hooks.example.com/announce" in template
        assert "generated-in-prod" not in template
        assert "internal-webhook-token" not in template
        assert "validator=" not in template
        assert "# Section: database" in template

    def test_template_publishes_each_shared_variable_exactly_once(
        self, deployed_app: _DeployedApp
    ) -> None:
        template = deployed_app.template

        # Every assignment line the two roots publish together appears once:
        # the shared release channel, and both observability variables the
        # worker reaches through the section it nests.
        assignment_names = [name for name, _ in _TEMPLATE_ASSIGNMENT.findall(template)]
        assert len(assignment_names) == len(set(assignment_names))

        # The worker's block lost its duplicated observability section...
        worker_block = template.split("# Configuration for WorkerConfig", 1)[1]
        assert "OBS_" not in worker_block
        # ...while the app's block keeps it and names the shared ownership.
        app_block = template.split("# Configuration for WorkerConfig", 1)[0]
        assert "# Section: observability" in app_block
        # Both the shared root-level variable and the shared section entry name
        # the root that reaches them.
        assert "# Also used by: WorkerConfig\n# RELEASE_CHANNEL=" in app_block
        assert "# Also used by: WorkerConfig\n# OBS_LOG_LEVEL=" in app_block
        # The worker's own webhook stays a separate entry declaring the
        # fallback; the app's entry names that coupling.
        assert "fallback_aliases=APP_ALERT_WEBHOOK" in worker_block
        assert "# Fallback alias for WORKER_ALERT_WEBHOOK in WorkerConfig" in app_block

    def test_compact_template_strips_prose_but_keeps_placeholders_and_assignments(
        self, deployed_app: _DeployedApp
    ) -> None:
        compact = deployed_app.compact_template

        # Description prose and example hints are stripped...
        assert "Service identity" not in compact
        assert "# Example:" not in compact
        # ...while masked sensitive placeholders survive either knob.
        assert "# APP_SECRET_KEY=your_secret_here" in compact
        assert "# APP_ANNOUNCE_WEBHOOK=https://hooks.example.com/announce" in compact
        # Assignment lines stay valid, and the reconciliation notes render
        # independently of both knobs.
        assert "# APP_DB_POOL_SIZE=10" in compact
        assert '# OBS_LOG_LEVEL="info"' in compact
        assert "# Also used by: WorkerConfig" in compact
        assert "# Fallback alias for WORKER_ALERT_WEBHOOK in WorkerConfig" in compact

    def test_populated_env_file_reads_back_without_duplicate_key_warnings(
        self, deployed_app: _DeployedApp
    ) -> None:
        # The .env was populated from the generated template, so a template
        # that published a shared variable twice would surface here as a
        # duplicate-key warning from the strict single-file reader.
        assert deployed_app.read_warnings == []
        for name, value in DEPLOYMENT.items():
            assert deployed_app.read_values[name] == value
        # Commented defaults came alive with their documented values.
        assert deployed_app.read_values["OBS_LOG_LEVEL"] == "info"
        assert deployed_app.read_values["APP_ALERT_WEBHOOK"] == "https://hooks.example.com/alert"

    def test_markdown_guides_group_sections_and_add_the_example_column_conditionally(
        self, deployed_app: _DeployedApp
    ) -> None:
        guides = deployed_app.guides

        assert guides.startswith("### AppConfig (prefix: `APP_`")
        assert "#### Section: database" in guides
        example_header = (
            "| ENV Variable | Type | Required | Default | Description | Constraints | Example |"
        )
        # The 7th Example column appears only where an example is declared:
        # both roots declare one, the nested database section does not.
        assert guides.count(example_header) == 2
        app_guide, worker_guide = guides.split("\n---\n")
        assert "| Example |" not in app_guide.split("#### Section: database")[1]
        assert "| Example |" in worker_guide
        assert "<secret>" in guides
        assert "live-secret-value" not in guides

    def test_markdown_guides_parse_with_code_span_headings_and_intact_tables(
        self, deployed_app: _DeployedApp
    ) -> None:
        import markdown as md_lib

        guides = deployed_app.guides
        html = md_lib.markdown(guides, extensions=["tables"])

        # The heading's prefix renders as a real code span, so the parser
        # emits a <code> element rather than escaped-underscore text.
        assert "<h3>AppConfig (prefix: <code>APP_</code>)</h3>" in html
        assert "<h3>WorkerConfig (prefix: <code>WORKER_</code>)</h3>" in html
        assert "\\_" not in html
        # Every Markdown table parsed as a table, cell text intact.
        assert html.count("<table>") == guides.count("| ENV Variable |")
        assert "<td>APP_SERVICE_NAME</td>" in html
        assert "<td><code>payments-service</code></td>" in html

    def test_deployment_loads_hermetically_and_restores_the_ambient_environment(
        self, deployed_app: _DeployedApp
    ) -> None:
        app = deployed_app.app
        worker = deployed_app.worker

        assert app.service_name == "payments"
        assert app.secret_key.get_secret_value() == "live-secret-value"
        assert app.announce_webhook == "live-webhook-token"
        assert str(app.dashboard_url) == "https://dashboard.example.com"
        assert str(app.database.url) == DEPLOYED_DSN
        # The `Field(validator=...)` hook capped the .env's 128.
        assert app.database.pool_size == 64
        assert worker.worker_id == "worker-07"
        # The env= override beat both the scrubbed ambient value and the .env.
        assert worker.queue_name == "from-deploy-override"

        # The one deduplicated release-channel entry reached both roots, the
        # shared observability section loaded from the same keys for each,
        # and the worker's unset webhook resolved through its fallback alias.
        assert app.release_channel == "stable"
        assert worker.release_channel == "stable"
        assert app.observability.log_level == "info"
        assert worker.observability.log_level == "info"
        assert str(worker.alert_webhook) == "https://hooks.example.com/alert"

        # Inside the block the ambient shell values and knob variables were
        # gone, and the dotfile knobs were pinned.
        assert "ENV" not in deployed_app.environ_inside_isolation
        assert "DOTENV_OVERRIDE" not in deployed_app.environ_inside_isolation
        assert "APP_SERVICE_NAME" not in deployed_app.environ_inside_isolation
        assert "DOTENV_LOAD_LOCAL" in deployed_app.environ_inside_isolation

        # ...and every polluted name is back on exit, nothing left behind.
        assert os.environ["ENV"] == "production"
        assert os.environ["DOTENV_OVERRIDE"] == "true"
        assert os.environ["APP_SERVICE_NAME"] == "from-ambient-shell"
        assert os.environ["WORKER_QUEUE_NAME"] == "from-ambient-shell"
        assert "DOTENV_LOAD_LOCAL" not in os.environ

    def test_loaded_configs_embed_into_pydantic_with_the_documented_masking(
        self, deployed_app: _DeployedApp
    ) -> None:
        snapshot = RuntimeSnapshot.model_validate(
            {"app": deployed_app.app, "worker": deployed_app.worker}
        )

        python_dump = snapshot.model_dump(mode="python")
        assert isinstance(python_dump["app"]["secret_key"], SecretStr)
        assert python_dump["app"]["secret_key"].get_secret_value() == "live-secret-value"
        assert isinstance(python_dump["app"]["database"]["url"], PostgresDsn)
        assert python_dump["worker"]["worker_id"] == "worker-07"

        json_dump = snapshot.model_dump(mode="json")
        assert json_dump["app"]["secret_key"] == SENSITIVE_MASK
        assert json_dump["app"]["announce_webhook"] == SENSITIVE_MASK
        assert json_dump["app"]["database"]["url"] == DEPLOYED_DSN

        # DSNs round-trip JSON losslessly; a secret only ever re-emerges masked.
        round_tripped = RuntimeSnapshot.model_validate_json(snapshot.model_dump_json())
        assert str(round_tripped.app.database.url) == DEPLOYED_DSN
        assert round_tripped.app.secret_key.get_secret_value() == SENSITIVE_MASK

        schema = snapshot.model_json_schema()
        assert schema["properties"]["app"]["properties"]["secret_key"]["format"] == "password"
        database_schema = schema["properties"]["app"]["properties"]["database"]
        assert database_schema["properties"]["url"]["format"] == "uri"

    def test_dict_payloads_embed_with_the_same_masking_as_loaded_instances(self) -> None:
        record = RuntimeSnapshot.model_validate(
            {
                "app": {
                    "service_name": "payments",
                    "secret_key": "payload-secret-value",
                    "announce_webhook": "payload-webhook-token",
                    "database": {"url": DEPLOYED_DSN},
                    "release_channel": "stable",
                },
                "worker": {"worker_id": "worker-08"},
            }
        )
        json_dump = record.model_dump(mode="json")

        assert json_dump["app"]["secret_key"] == SENSITIVE_MASK
        assert json_dump["app"]["announce_webhook"] == SENSITIVE_MASK
        assert json_dump["app"]["database"]["url"] == DEPLOYED_DSN
        assert json_dump["worker"]["worker_id"] == "worker-08"


# Runs in a fresh interpreter with pydantic blocked on sys.meta_path: it must
# import and operate the full delivered surface -- the package root, its
# testing helpers, and the docs generators -- without Pydantic anywhere.
_ZERO_PYDANTIC_SURFACE_SCRIPT = """\
import sys


class _BlockedPydanticFinder:
    BLOCKED = frozenset({"pydantic", "pydantic_core"})

    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in self.BLOCKED:
            raise ImportError(f"{fullname} is blocked for this check")


for name in list(sys.modules):
    if name.split(".")[0] in _BlockedPydanticFinder.BLOCKED:
        del sys.modules[name]
sys.meta_path.insert(0, _BlockedPydanticFinder())

import dotenvmodel
import dotenvmodel.testing
from dotenvmodel import (
    DotEnvConfig,
    Field,
    PostgresDsn,
    SecretStr,
    describe_configs,
    generate_env_example,
)
from dotenvmodel.testing import isolated_env


class Settings(DotEnvConfig):
    env_prefix = "ZD_"
    token: SecretStr = Field(default=SecretStr("boot-secret"))
    dsn: PostgresDsn = Field()


example = generate_env_example(Settings, line_ending="\\n", comment_required=True)
guides = describe_configs([Settings], output_format="markdown", line_ending="\\n")
with isolated_env(Settings, env={"ZD_DSN": "postgresql://user:pass@localhost/db"}):
    loaded = Settings.load(read_dotfiles=False)

assert loaded.token.get_secret_value() == "boot-secret"
assert str(loaded.dsn) == "postgresql://user:pass@localhost/db"
assert "# ZD_TOKEN=your_secret_here" in example
assert "ZD\\_TOKEN" in guides  # Markdown output escapes the underscore.
assert "pydantic" not in sys.modules and "pydantic_core" not in sys.modules
print("ok")
"""


def test_full_public_surface_operates_without_pydantic_installed() -> None:
    """Every delivered entry point works when pydantic is absent entirely.

    Blocking ``pydantic``/``pydantic_core`` on ``sys.meta_path`` in a fresh
    interpreter is the real condition: this module imports Pydantic itself,
    so only a subprocess can observe the dependency-free operation.
    """
    result = subprocess.run(
        [sys.executable, "-c", _ZERO_PYDANTIC_SURFACE_SCRIPT],
        capture_output=True,
        text=True,
        timeout=10,
    )

    # Surface the child's traceback (blocked import, failed assert) on failure.
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_runtime_metadata_declares_no_pydantic_requirement() -> None:
    """The installed distribution's runtime requirements never name pydantic."""
    requires = importlib.metadata.requires("dotenvmodel")

    assert requires is not None
    assert not any("pydantic" in requirement for requirement in requires)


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
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=10
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False False"


type _CyclicSectionARef = _CyclicSectionA
type _CyclicSectionBRef = _CyclicSectionB


class _CyclicSectionA(DotEnvConfig):
    child: _CyclicSectionBRef = Field()


class _CyclicSectionB(DotEnvConfig):
    parent: _CyclicSectionARef = Field()


type _CyclicOptionalNodeRef = _CyclicOptionalNode | None


class _CyclicOptionalNode(DotEnvConfig):
    child: _CyclicOptionalNodeRef = Field(default=None)


class TestOptionalSectionsAndTypeFeaturesInterop:
    """Pydantic interop covers Optional[NestedConfig], dates, bounds, finite, aliases, and casefolding."""

    def test_optional_nested_section_absent_active_and_json_roundtrip(self) -> None:
        class OptCache(DotEnvConfig):
            env_prefix = "PYD_OPT_CACHE_"
            host: str = Field(default="localhost")
            password: SecretStr = Field(default=SecretStr("cache-secret"))
            audit_tag: str = Field(default="internal-tag", sensitive=True)

        class App(DotEnvConfig):
            env_prefix = "PYD_OPT_APP_"
            launch: date = Field(
                default=date(2025, 6, 1),
                ge=date(2020, 1, 1),
                le=date(2030, 12, 31),
            )
            cache: OptCache | None = Field(default=None)

        class Host(BaseModel):
            cfg: App

        # Absent optional section (omitted and explicit None).
        for payload in ({}, {"cache": None}):
            model = Host.model_validate({"cfg": payload})
            assert model.cfg.cache is None
            assert model.cfg.launch == date(2025, 6, 1)
            assert model.model_dump(mode="python")["cfg"]["cache"] is None
            assert model.model_dump(mode="python")["cfg"]["launch"] == date(2025, 6, 1)
            dumped_json = json.loads(model.model_dump_json())
            assert dumped_json == {"cfg": {"launch": "2025-06-01", "cache": None}}

        # Active optional section via mapping.
        active = Host.model_validate(
            {
                "cfg": {
                    "launch": "2026-04-15",
                    "cache": {"host": "redis.internal", "password": "live-password"},
                }
            }
        )
        assert active.cfg.cache is not None
        assert active.cfg.cache.host == "redis.internal"
        assert active.cfg.cache.password.get_secret_value() == "live-password"
        python_dump = active.model_dump(mode="python")
        assert isinstance(python_dump["cfg"]["cache"]["password"], SecretStr)
        assert python_dump["cfg"]["launch"] == date(2026, 4, 15)

        json_dump = json.loads(active.model_dump_json())
        assert json_dump == {
            "cfg": {
                "launch": "2026-04-15",
                "cache": {
                    "host": "redis.internal",
                    "password": SENSITIVE_MASK,
                    "audit_tag": SENSITIVE_MASK,
                },
            }
        }
        assert "live-password" not in active.model_dump_json()
        assert "internal-tag" not in active.model_dump_json()

        # JSON schema exposes the optional nested section as nullable.
        schema = Host.model_json_schema()
        cfg_props = schema["properties"]["cfg"]["properties"]
        assert cfg_props["launch"]["format"] == "date"
        cache_variants = cfg_props["cache"]["anyOf"]
        assert any(variant.get("type") == "null" for variant in cache_variants)
        assert any(variant.get("type") == "object" for variant in cache_variants)

    def test_optional_nested_section_prebuilt_instances_serialize_cleanly(self) -> None:
        class OptCache(DotEnvConfig):
            env_prefix = "PYD_PRE_CACHE_"
            host: str = Field(default="localhost")
            token: SecretStr = Field(default=SecretStr("prebuilt-secret"))

        class App(DotEnvConfig):
            env_prefix = "PYD_PRE_APP_"
            cache: OptCache | None = Field(default=None)

        class DirectHost(BaseModel):
            cache: OptCache | None = None

        class ParentHost(BaseModel):
            cfg: App

        prebuilt_cache = OptCache.load_from_dict(
            {"PYD_PRE_CACHE_HOST": "cache.prod", "PYD_PRE_CACHE_TOKEN": "top-secret"}
        )
        direct_model = DirectHost.model_validate({"cache": prebuilt_cache})
        assert direct_model.cache is prebuilt_cache
        assert json.loads(direct_model.model_dump_json()) == {
            "cache": {"host": "cache.prod", "token": SENSITIVE_MASK}
        }
        assert DirectHost.model_validate({"cache": None}).cache is None

        prebuilt_app = App.load_from_dict(
            {"PYD_PRE_CACHE_HOST": "cache.prod", "PYD_PRE_CACHE_TOKEN": "top-secret"}
        )
        parent_model = ParentHost.model_validate({"cfg": prebuilt_app})
        assert parent_model.cfg is prebuilt_app
        assert json.loads(parent_model.model_dump_json()) == {
            "cfg": {"cache": {"host": "cache.prod", "token": SENSITIVE_MASK}}
        }

    def test_explicitly_required_optional_section_enforces_activation_in_pydantic(self) -> None:
        class OptDb(DotEnvConfig):
            env_prefix = "PYD_REQ_OPT_DB_"
            host: str = Field()
            port: int = Field(default=5432)

        class App(DotEnvConfig):
            db: OptDb | None = Field(...)

        class Host(BaseModel):
            cfg: App

        with pytest.raises(ValidationError) as exc_info:
            Host.model_validate({"cfg": {}})

        message = str(exc_info.value)
        assert "Missing required section 'db'" in message
        assert "environment" not in message.lower()
        assert ".env" not in message
        assert "PYD_REQ_OPT_DB_HOST" not in message

        active = Host.model_validate({"cfg": {"db": {"host": "db.internal"}}})
        assert active.cfg.db is not None
        assert active.cfg.db.host == "db.internal"
        assert active.cfg.db.port == 5432
        assert json.loads(active.model_dump_json()) == {
            "cfg": {"db": {"host": "db.internal", "port": 5432}}
        }

    def test_sensitive_optional_section_masks_active_and_preserves_none_in_json(self) -> None:
        class OptCreds(DotEnvConfig):
            username: str = Field(default="admin")

        class App(DotEnvConfig):
            creds: OptCreds | None = Field(default=None, sensitive=True)

        class Host(BaseModel):
            cfg: App

        inactive = Host.model_validate({"cfg": {}})
        assert json.loads(inactive.model_dump_json()) == {"cfg": {"creds": None}}

        active = Host.model_validate({"cfg": {"creds": {"username": "root"}}})
        assert json.loads(active.model_dump_json()) == {"cfg": {"creds": SENSITIVE_MASK}}
        assert "root" not in active.model_dump_json()

    def test_cyclic_optional_section_schema_generation_terminates(self) -> None:
        class Host(BaseModel):
            cfg: _CyclicOptionalNode

        schema = Host.model_json_schema()
        child_variants = schema["properties"]["cfg"]["properties"]["child"]["anyOf"]
        assert any(variant.get("type") == "null" for variant in child_variants)
        assert any(variant.get("type") == "object" for variant in child_variants)

    def test_multi_alias_temporal_bounds_finiteness_and_case_insensitive_choices(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class RichConfig(DotEnvConfig):
            allow_non_finite = False
            api_key: str = Field(default="default-key", alias=["PYD_NEW_KEY", "PYD_OLD_KEY"])
            launch: date = Field(ge=date(2020, 1, 1), le=date(2030, 12, 31))
            ratio: float = Field(default=0.5)
            strict_weight: float = Field(default=1.0, finite=True)
            tier: Literal["Dev", "Prod"] = Field(default="Dev", case_sensitive=False)
            log_level: str = Field(
                default="INFO", choices=["DEBUG", "INFO", "ERROR"], case_sensitive=False
            )

        class Host(BaseModel):
            cfg: RichConfig

        # Ambient primary and fallback aliases must never bleed into mapping validation.
        monkeypatch.setenv("PYD_NEW_KEY", "ambient-new")
        monkeypatch.setenv("PYD_OLD_KEY", "ambient-old")

        model = Host.model_validate(
            {
                "cfg": {
                    "launch": "2025-07-04",
                    "ratio": 0.75,
                    "strict_weight": 2.5,
                    "tier": "prod",
                    "log_level": "debug",
                }
            }
        )
        assert model.cfg.api_key == "default-key"
        assert model.cfg.launch == date(2025, 7, 4)
        assert model.cfg.tier == "Prod"
        assert model.cfg.log_level == "DEBUG"
        assert json.loads(model.model_dump_json()) == {
            "cfg": {
                "api_key": "default-key",
                "launch": "2025-07-04",
                "ratio": 0.75,
                "strict_weight": 2.5,
                "tier": "Prod",
                "log_level": "DEBUG",
            }
        }

        # Temporal bound violation -> ValidationError.
        with pytest.raises(ValidationError):
            Host.model_validate({"cfg": {"launch": "2019-12-31"}})

        # Non-finite values rejected under allow_non_finite=False and Field(finite=True).
        with pytest.raises(ValidationError):
            Host.model_validate({"cfg": {"launch": "2025-07-04", "ratio": float("nan")}})
        with pytest.raises(ValidationError):
            Host.model_validate({"cfg": {"launch": "2025-07-04", "strict_weight": "inf"}})

        # Invalid case-insensitive choice -> ValidationError.
        with pytest.raises(ValidationError):
            Host.model_validate({"cfg": {"launch": "2025-07-04", "log_level": "TRACE"}})


class _JourneyService(DotEnvConfig):
    """The deepest section of the journey's multi-level sensitive mount."""

    env_prefix = "PJ_STACK_SERVICE_"
    healthcheck_token: str = Field(default="unset-healthcheck-token")


class _JourneyStack(DotEnvConfig):
    """The middle section of the journey's multi-level sensitive mount."""

    env_prefix = "PJ_STACK_"
    region: str = Field(default="unset-region")
    service: _JourneyService = Field(default_factory=_JourneyService)


type _MountedSecrets = SectionSecrets


class _JourneyApp(DotEnvConfig):
    """One deployment combining every nested sensitive-mount shape.

    The same `SectionSecrets` class is mounted sensitively (plain, through a
    PEP 695 alias, and inside the multi-level stack), publicly as a sibling,
    and as the optional `watch` section, so every Pydantic surface must agree
    on one loaded graph.
    """

    env_prefix = "PJ_"
    secret: SectionSecrets = Field(default_factory=SectionSecrets, sensitive=True)
    public: SectionSecrets = Field(default_factory=SectionSecrets)
    aliased: _MountedSecrets = Field(default_factory=SectionSecrets, sensitive=True)
    stack: _JourneyStack = Field(default_factory=_JourneyStack, sensitive=True)
    watch: SectionSecrets | None = Field(default=None, sensitive=True)


# What the deployment loads: the SectionSecrets mounts share their env vars,
# so one USERNAME value feeds every mount, and the stack carries live values.
JOURNEY_DEPLOYMENT = {
    "USERNAME": "deploy-user",
    "PJ_STACK_REGION": "eu-west-1",
    "PJ_STACK_SERVICE_HEALTHCHECK_TOKEN": "live-healthcheck-token",
}

JOURNEY_PUBLIC_SECRETS_JSON = {
    "username": "deploy-user",
    "deployment": "deployment-secret",
    "tier": "tier-secret",
}

SENSITIVE_BRANCHES = ("secret", "aliased", "stack", "watch")


class _JourneyHost(BaseModel):
    """The deployment's config root embedded as a Pydantic model field."""

    app: _JourneyApp


class _JourneyDirectHost(BaseModel):
    """A host holding an extracted section instance directly."""

    cfg: SectionSecrets


class _JourneyGraftReceiver(DotEnvConfig):
    """A receiver whose non-sensitive field accepts a grafted section."""

    env_prefix = "PJ_GRAFT_"
    borrowed: SectionSecrets | None = Field(default=None)


class _JourneyGraftHost(BaseModel):
    """A host holding a receiver config that grafted a sensitive section."""

    cfg: _JourneyGraftReceiver


class TestAssembledNestedSensitiveInterop:
    """One loaded deployment proves the Pydantic surfaces agree with the mounts.

    The same `load_from_dict()` instance is embedded, extracted, and grafted,
    so a mismatch between the validation schema, the Python and JSON dumps,
    and the dotenvmodel display surfaces fails here even when every
    per-surface suite above stays green.
    """

    @pytest.fixture
    def app(self) -> _JourneyApp:
        return _JourneyApp.load_from_dict(JOURNEY_DEPLOYMENT)

    def test_the_loaded_deployment_serializes_live_in_python_and_masked_in_json(
        self, app: _JourneyApp
    ) -> None:
        host = _JourneyHost.model_validate({"app": app})

        python_dump = host.model_dump(mode="python")
        assert python_dump["app"]["secret"]["username"] == "deploy-user"
        assert python_dump["app"]["stack"]["service"]["healthcheck_token"] == (
            "live-healthcheck-token"
        )
        assert python_dump["app"]["watch"]["username"] == "deploy-user"

        json_dump = host.model_dump(mode="json")
        for branch in SENSITIVE_BRANCHES:
            assert json_dump["app"][branch] == SENSITIVE_MASK, branch
        assert json_dump["app"]["public"] == JOURNEY_PUBLIC_SECRETS_JSON
        assert json.loads(host.model_dump_json())["app"]["secret"] == SENSITIVE_MASK

        # The optional watch section serializes as null when it never resolved.
        inactive = _JourneyHost.model_validate({"app": _JourneyApp.load_from_dict({})})
        assert inactive.model_dump(mode="json")["app"]["watch"] is None

        # The serialization schema stays honest: whole-section string masks on
        # the sensitive mounts (anyOf-with-null on the optional one), the
        # object shape on the public sibling.
        properties = _JourneyHost.model_json_schema(mode="serialization")["properties"]["app"][
            "properties"
        ]
        for branch in ("secret", "aliased", "stack"):
            assert properties[branch] == {"title": properties[branch]["title"], "type": "string"}, (
                branch
            )
        assert properties["watch"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
        assert properties["public"]["type"] == "object"

    def test_the_validation_schema_suppresses_members_only_under_sensitive_mounts(
        self, app: _JourneyApp
    ) -> None:
        schema = _JourneyHost.model_json_schema(mode="validation")
        properties = schema["properties"]["app"]["properties"]

        for branch in SENSITIVE_BRANCHES:
            branch_json = json.dumps(properties[branch])
            assert "$ref" not in branch_json, branch
            assert "tier-secret" not in branch_json, branch
            assert "deployment-secret" not in branch_json, branch

        # The public sibling of the same class keeps its value-bearing schema.
        assert properties["public"]["properties"]["tier"]["const"] == "tier-secret"

    def test_extracted_and_grafted_sections_fail_closed_in_json_and_stay_live_in_python(
        self, app: _JourneyApp
    ) -> None:
        direct = _JourneyDirectHost.model_validate({"cfg": app.secret})

        python_dump = direct.model_dump(mode="python")
        assert python_dump["cfg"]["username"] == "deploy-user"
        assert python_dump["cfg"]["deployment"] == DeploymentTarget.PROD

        adapter = TypeAdapter(SectionSecrets)

        def _make_direct_trigger(
            mode: Literal["dict", "json", "adapter"],
        ) -> Callable[[list[Callable[[], object]]], None]:
            def _run(refs: list[Callable[[], object]]) -> None:
                loaded = _JourneyApp.load_from_dict(JOURNEY_DEPLOYMENT)
                extracted = loaded.secret
                host = _JourneyDirectHost.model_validate({"cfg": extracted})
                refs.extend((weakref.ref(loaded), weakref.ref(extracted), weakref.ref(host)))
                try:
                    if mode == "dict":
                        host.model_dump(mode="json")
                    elif mode == "json":
                        host.model_dump_json()
                    else:
                        adapter.dump_json(extracted)
                finally:
                    del loaded, extracted, host

            return _run

        for mode in ("dict", "json", "adapter"):
            error = _assert_serialization_error_does_not_retain(_make_direct_trigger(mode))
            assert isinstance(error, ValueError)
            assert_secret_absent_from_chain(error, "deploy-user", "tier-secret")
            message = str(error)
            assert "SectionSecrets" in message
            assert "inherited sensitive=True" in message
            assert "through a field declared sensitive=True" in message
            assert "Python mode" in message
            assert "Serialize the enclosing root config" not in message

        # A section grafted under a non-sensitive field of another config fails
        # closed the same way, while a plain config still serializes its own
        # section to a JSON object: the guard keys on provenance, not class.
        receiver = _JourneyGraftReceiver.load_from_dict({})
        receiver.borrowed = app.secret
        grafted = _JourneyGraftHost.model_validate({"cfg": receiver})

        assert grafted.model_dump(mode="python")["cfg"]["borrowed"]["tier"] == "tier-secret"

        def _make_grafted_trigger(
            mode: Literal["dict", "json"],
        ) -> Callable[[list[Callable[[], object]]], None]:
            def _run(refs: list[Callable[[], object]]) -> None:
                loaded = _JourneyApp.load_from_dict(JOURNEY_DEPLOYMENT)
                extracted = loaded.secret
                graft_receiver = _JourneyGraftReceiver.load_from_dict({})
                graft_receiver.borrowed = extracted
                graft_host = _JourneyGraftHost.model_validate({"cfg": graft_receiver})
                refs.extend(
                    (
                        weakref.ref(loaded),
                        weakref.ref(extracted),
                        weakref.ref(graft_receiver),
                        weakref.ref(graft_host),
                    )
                )
                try:
                    if mode == "dict":
                        graft_host.model_dump(mode="json")
                    else:
                        graft_host.model_dump_json()
                finally:
                    del loaded, extracted, graft_receiver, graft_host

            return _run

        for mode in ("dict", "json"):
            grafted_error = _assert_serialization_error_does_not_retain(_make_grafted_trigger(mode))
            assert_secret_absent_from_chain(grafted_error, "deploy-user", "tier-secret")
            grafted_message = str(grafted_error)
            assert "SectionSecrets" in grafted_message
            assert "through a field declared sensitive=True" in grafted_message
            assert "Serialize the enclosing root config" not in grafted_message

        standalone = SectionSecrets.load_from_dict({})
        assert json.loads(TypeAdapter(SectionSecrets).dump_json(standalone)) == dict(
            SECTION_SECRETS_JSON
        )

    def test_the_embedded_instance_agrees_with_the_dotenvmodel_surfaces(
        self, app: _JourneyApp
    ) -> None:
        # repr masks every sensitive mount and keeps the public sibling
        # readable; the multi-level child keeps its own masked repr.
        assert "live-healthcheck-token" not in repr(app)
        assert "secret='**********'" in repr(app)
        assert "stack='**********'" in repr(app)
        assert "watch='**********'" in repr(app)
        assert "deploy-user" in repr(app.public)
        assert repr(app.stack) == ("_JourneyStack(region='**********', service='**********')")

        # The scrubber yields exactly the mounted secrets once, deduped across
        # the four mounts that share them.
        yielded = list(app.iter_sensitive_values())
        assert set(yielded) == {
            "deploy-user",
            "deployment-secret",
            "tier-secret",
            "eu-west-1",
            "live-healthcheck-token",
        }
        assert len(yielded) == len(set(yielded))

        # A public child of the same class serializes to a JSON object as usual.
        assert json.loads(TypeAdapter(SectionSecrets).dump_json(app.public)) == (
            JOURNEY_PUBLIC_SECRETS_JSON
        )
