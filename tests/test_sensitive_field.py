"""Behavioural tests for the per-field ``sensitive=True`` masking opt-in.

The flag lets a field declared as a plain runtime type (typically ``str``) be
masked across the load-time error and display surfaces, without changing what
the field holds. These tests drive the real load/describe entry points and
assert both that the secret is absent and that the runtime value is unchanged.
"""

import gc
import json
import logging
import os
import sys
import threading
import weakref
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from uuid import UUID

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    HttpUrl,
    MultipleValidationErrors,
    PostgresDsn,
    SecretStr,
    TypeCoercionError,
    ValidatorContext,
    field_validator,
)
from dotenvmodel._constants import SENSITIVE_MASK
from dotenvmodel.coercion import coerce_value
from dotenvmodel.describe.formatters import format_constraints, format_default
from dotenvmodel.fields import FieldInfo
from tests.conftest import assert_secret_absent_from_chain, generated_keys, generated_value


class _CredEnum(Enum):
    """Enum whose members hold sensitive credentials."""

    PRIMARY = SecretStr("enum-secret-primary")
    SECONDARY = SecretStr("enum-secret-secondary")


# ``Value: '**********'`` — the shared plain-string mask, never a SecretStr.
MASK = "'**********'"

DSN_WITH_PASSWORD = "postgresql://user:hunter2-password@localhost/db"


def _config_class(field_type: Any, **field_kwargs: Any) -> type[DotEnvConfig]:
    """Build a config class with one ``secret`` field of ``field_type``."""
    namespace: dict[str, Any] = {
        "__annotations__": {"secret": field_type},
        "secret": Field(**field_kwargs),
    }
    return type("Config", (DotEnvConfig,), namespace)


def _assert_no_secret(err: BaseException, secret: str) -> None:
    """Assert ``secret`` appears nowhere in the error or its chain."""
    exc: BaseException | None = err
    while exc is not None:
        assert secret not in str(exc)
        assert secret not in repr(getattr(exc, "value", ""))
        exc = exc.__cause__ or exc.__context__


class TestSensitiveFlagDeclaration:
    """The ``sensitive`` keyword is recorded on ``FieldInfo`` and type-checked."""

    def test_defaults_to_false(self) -> None:
        """A plain ``Field()`` is not sensitive."""
        assert Field().sensitive is False
        assert Field(sensitive=True).sensitive is True

    @pytest.mark.parametrize("value", ["yes", 1, None, 0])
    def test_rejects_non_bool(self, value: object) -> None:
        """Anything but a real bool is rejected at declaration time."""
        with pytest.raises(TypeError, match="sensitive must be bool"):
            # Deliberately wrong type to prove the declaration contract rejects it.
            Field(sensitive=value)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    def test_field_info_rejects_non_bool_directly(self) -> None:
        """The ``FieldInfo`` constructor enforces the same contract as ``Field``."""
        with pytest.raises(TypeError, match="sensitive must be bool"):
            # Deliberately wrong type to prove FieldInfo enforces the same contract.
            FieldInfo(sensitive="yes")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    def test_invalid_sensitive_union_declaration_masks_authored_values(self) -> None:
        with pytest.raises(TypeError) as exc_info:

            class Config(DotEnvConfig):
                value: int | Literal["secret-member"] = Field(
                    starts_with="secret-prefix", sensitive=True
                )

        assert_secret_absent_from_chain(exc_info.value, "secret-member", "secret-prefix")


class TestSensitiveConstraintErrors:
    """Every built-in constraint masks the reported value of a sensitive field."""

    @pytest.mark.parametrize(
        ("field_type", "constraints", "raw_value", "expected_constraint"),
        [
            pytest.param(int, {"ge": 10}, "-98765", "ge=10", id="ge"),
            pytest.param(int, {"le": 10}, "99999", "le=10", id="le"),
            pytest.param(int, {"gt": 0}, "-5", "gt=0", id="gt"),
            pytest.param(int, {"lt": 0}, "5", "lt=0", id="lt"),
            pytest.param(int, {"multiple_of": 10}, "98765", "multiple_of=10", id="multiple_of"),
            pytest.param(
                str, {"min_length": 32}, "hunter2-string", "min_length=32", id="min_length"
            ),
            pytest.param(str, {"max_length": 5}, "hunter2-max", "max_length=5", id="max_length"),
            pytest.param(str, {"regex": "^token-"}, "hunter2-regex", "regex='^token-'", id="regex"),
            pytest.param(
                str,
                {"starts_with": "token-"},
                "hunter2-starts",
                "starts_with='token-'",
                id="starts_with",
            ),
            pytest.param(
                str,
                {"ends_with": "-suffix"},
                "hunter2-ends",
                "ends_with='-suffix'",
                id="ends_with",
            ),
            pytest.param(
                str,
                {"choices": ["alpha", "beta"]},
                "hunter2-choice",
                "choices=['<secret>', '<secret>']",
                id="choices",
            ),
            pytest.param(
                list[str], {"min_items": 2}, "hunter2-item", "min_items=2", id="min_items"
            ),
            pytest.param(
                list[str],
                {"max_items": 2},
                "hunter2-a,hunter2-b,hunter2-c",
                "max_items=2",
                id="max_items",
            ),
            pytest.param(
                UUID,
                {"uuid_version": 4},
                "c232ab00-9414-11ec-b3c8-9f6bdeced846",
                "uuid_version=4",
                id="uuid_version",
            ),
        ],
    )
    def test_every_builtin_constraint_masks_the_value(
        self,
        field_type: type,
        constraints: dict[str, Any],
        raw_value: str,
        expected_constraint: str,
    ) -> None:
        """Each constraint reports the mask, an empty chain, and no plaintext."""
        config_cls = _config_class(field_type, sensitive=True, **constraints)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"SECRET": raw_value})

        err = exc_info.value
        assert err.value == "**********"
        assert err.constraint == expected_constraint
        assert MASK in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None
        _assert_no_secret(err, raw_value)

    def test_sensitive_multiple_of_finiteness_violation_masks_value(self) -> None:
        """A non-finite value under a step is masked like any other failure."""
        config_cls = _config_class(float, sensitive=True, multiple_of=0.5)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"SECRET": "nan"})

        err = exc_info.value
        assert err.value == "**********"
        assert err.constraint == "finite"
        assert MASK in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None
        assert "nan" not in str(err)

    def test_template_default_masks_resolved_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A ``${VAR}`` default's resolved secret never reaches the error."""

        monkeypatch.setenv("SENSITIVE_TOKEN", "hunter2-resolved")

        class Config(DotEnvConfig):
            token: str = Field(default="${SENSITIVE_TOKEN}", min_length=100, sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        err = exc_info.value
        assert err.value == "**********"
        assert err.constraint == "min_length=100"
        assert err.__cause__ is None
        assert err.__context__ is None
        _assert_no_secret(err, "hunter2-resolved")

    def test_sensitive_constraint_drops_preexisting_exception_context(self) -> None:
        """A masked constraint failure must not retain the caller's active exception."""
        config_cls = _config_class(str, sensitive=True, min_length=100)

        try:
            raise ValueError("hunter2-ambient")
        except ValueError:
            with pytest.raises(ConstraintViolationError) as exc_info:
                config_cls.load_from_dict({"SECRET": "hunter2-field"})

        err = exc_info.value
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        _assert_no_secret(err, "hunter2-ambient")
        _assert_no_secret(err, "hunter2-field")

    def test_aggregated_errors_mask_every_value(self) -> None:
        """``MultipleValidationErrors`` carries only masked values."""

        class Config(DotEnvConfig):
            first: str = Field(sensitive=True, min_length=32)
            second: str = Field(sensitive=True, choices=["alpha"])

        with pytest.raises(MultipleValidationErrors) as exc_info:
            Config.load_from_dict({"FIRST": "hunter2-first", "SECOND": "hunter2-second"})

        err = exc_info.value
        assert [error.value for error in err.errors] == ["**********", "**********"]
        _assert_no_secret(err, "hunter2-first")
        _assert_no_secret(err, "hunter2-second")


class TestSensitiveCoercionErrors:
    """Coercion failures are sanitized for a sensitive plain-type field."""

    def test_env_value_masks_coercion_error(self) -> None:
        """A bad external value is masked, with an empty exception chain."""

        class Config(DotEnvConfig):
            secret: int = Field(sensitive=True)

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"SECRET": "hunter2-coercion"})

        err = exc_info.value
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        _assert_no_secret(err, "hunter2-coercion")

    def test_str_default_masks_coercion_error(self) -> None:
        """The default-path coercion error is masked too."""

        class Config(DotEnvConfig):
            secret: int = Field(default="hunter2-default", sensitive=True)

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({})

        err = exc_info.value
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        _assert_no_secret(err, "hunter2-default")

    def test_path_resolution_warning_masks_value(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A path resolution warning exposes neither the value nor exception text."""
        secret = "hunter2-path-secret"

        def fail_resolve(path: Path) -> Path:
            raise OSError(f"cannot resolve {path}")

        monkeypatch.setattr(Path, "resolve", fail_resolve)

        class Config(DotEnvConfig):
            secret_path: Path = Field(sensitive=True)

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            config = Config.load_from_dict({"SECRET_PATH": secret})

        assert config.secret_path == Path(secret)
        assert secret not in caplog.text
        assert "**********" in caplog.text

    def test_json_array_lookalike_warning_names_no_value(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The JSON-array hint stays value-free on a sensitive collection."""

        class Config(DotEnvConfig):
            secrets: list[SecretStr] = Field()

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            config = Config.load_from_dict({"SECRETS": '["hunter2-item", "other"]'})

        assert [secret.get_secret_value() for secret in config.secrets] == [
            '["hunter2-item"',
            '"other"]',
        ]
        assert "Json[list]" in caplog.text
        assert "hunter2-item" not in caplog.text
        assert "other" not in caplog.text

    def test_sensitive_literal_values_never_render_in_coercion_errors(self) -> None:
        """A rejected Literal value stays out of the exception's rendered type."""

        class Config(DotEnvConfig):
            token: Literal["hunter2"] = Field(sensitive=True)

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"TOKEN": "wrong-value"})

        err = exc_info.value
        assert err.value == "**********"
        assert "wrong-value" not in str(err)
        assert "hunter2" not in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None

    @pytest.mark.parametrize(
        ("field_type", "raw_template", "field_info", "expected_locator"),
        [
            pytest.param(
                list[int],
                "1,{secret}",
                Field(sensitive=True),
                "list element at index 1",
                id="list-sensitive-flag",
            ),
            pytest.param(
                set[int],
                "1,{secret}",
                Field(sensitive=True),
                "set element at index 1",
                id="set-sensitive-flag",
            ),
            pytest.param(
                tuple[int, ...],
                "1,{secret}",
                Field(sensitive=True),
                "tuple element at index 1",
                id="variadic-tuple-sensitive-flag",
            ),
            pytest.param(
                tuple[int, str],
                "{secret},ok",
                Field(sensitive=True),
                "tuple element at index 0",
                id="fixed-tuple-sensitive-flag",
            ),
            pytest.param(
                dict[str, int],
                "key={secret}",
                Field(sensitive=True),
                "dict value at entry 0",
                id="dict-bad-value-sensitive-flag",
            ),
            pytest.param(
                dict[int, str],
                "{secret}=val",
                Field(sensitive=True),
                "dict key at entry 0",
                id="dict-bad-key-sensitive-flag",
            ),
            pytest.param(
                dict[str, int],
                "{secret}",
                Field(sensitive=True),
                "Expected 'key=value', got: **********",
                id="dict-missing-equals-sensitive-flag",
            ),
            pytest.param(
                list[_CredEnum],
                "{secret}",
                Field(),
                "list element at index 0",
                id="list-cred-enum",
            ),
            pytest.param(
                tuple[_CredEnum, int],
                "{secret},1",
                Field(),
                "tuple element at index 0",
                id="fixed-tuple-cred-enum",
            ),
            pytest.param(
                tuple[list[int], SecretStr],
                "{secret},tok",
                Field(),
                "tuple element at index 0",
                id="nested-tuple-list-secretstr",
            ),
        ],
    )
    def test_direct_collection_coercion_redacts_and_detaches_ambient_context(
        self,
        field_type: Any,
        raw_template: str,
        field_info: FieldInfo,
        expected_locator: str,
    ) -> None:
        """Direct `coerce_value()` on sensitive collections masks values and detaches chains."""
        secret = "hunter2-direct-collection-secret"
        raw_value = raw_template.format(secret=secret)

        try:
            raise RuntimeError(f"ambient {secret}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                coerce_value("secret", raw_value, field_type, "SECRET", field_info)

        err = exc_info.value
        assert expected_locator in str(err)
        assert_secret_absent_from_chain(err, secret)
        assert err.__cause__ is None
        assert err.__context__ is None

    @pytest.mark.parametrize(
        "field_type",
        [
            pytest.param(int, id="int"),
            pytest.param(float, id="float"),
            pytest.param(Decimal, id="Decimal"),
            pytest.param(bool, id="bool"),
            pytest.param(UUID, id="UUID"),
            pytest.param(date, id="date"),
            pytest.param(datetime, id="datetime"),
            pytest.param(timedelta, id="timedelta"),
        ],
    )
    def test_direct_scalar_coercion_masks_value_and_detaches_ambient_context(
        self, field_type: Any
    ) -> None:
        """Direct `coerce_value()` on sensitive scalars masks the input and detaches chains."""
        secret = "hunter2-direct-scalar"

        try:
            raise RuntimeError(f"ambient {secret}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                coerce_value("secret", secret, field_type, "SECRET", Field(sensitive=True))

        err = exc_info.value
        assert err.value == SENSITIVE_MASK
        assert err.error_msg == "value was redacted because the field is sensitive"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, secret)

    def test_direct_plain_enum_coercion_masks_value_and_hides_members(self) -> None:
        """Direct `coerce_value()` on a sensitive plain Enum never enumerates members."""

        class PlainEnum(Enum):
            ALPHA = "secret-alpha-member"
            BETA = "secret-beta-member"

        secret = "hunter2-enum-input"

        try:
            raise RuntimeError(f"ambient {secret}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                coerce_value("secret", secret, PlainEnum, "SECRET", Field(sensitive=True))

        err = exc_info.value
        assert err.value == SENSITIVE_MASK
        assert "Value must be one of the allowed sensitive values" in err.error_msg
        assert "secret-alpha-member" not in str(err)
        assert "secret-beta-member" not in str(err)
        assert "ALPHA" not in str(err)
        assert "BETA" not in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, secret)

    @pytest.mark.parametrize(
        ("raw_value", "expected_value"),
        [
            pytest.param("", SENSITIVE_MASK, id="empty-string"),
            pytest.param(None, None, id="none"),
        ],
    )
    def test_direct_sensitive_enum_empty_or_none_detaches_ambient_context(
        self, raw_value: str | None, expected_value: object
    ) -> None:
        """Blank or None sensitive Enum errors mask empty text and detach ambient exceptions."""

        class PlainEnum(Enum):
            ALPHA = "secret-alpha-member"

        ambient = "hunter2-ambient-enum"

        try:
            raise RuntimeError(ambient)
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                coerce_value("secret", raw_value, PlainEnum, "SECRET", Field(sensitive=True))

        err = exc_info.value
        assert err.value == expected_value
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, ambient)

    def test_direct_mixed_sensitive_enum_coercion_hides_all_members(self) -> None:
        """A type-derived sensitive Enum hides both SecretStr and plain members on error."""

        class MixedCredEnum(Enum):
            TOKEN = SecretStr("secret-token-member")
            LABEL = "plain-label-member"

        secret = "hunter2-mixed-enum"

        try:
            raise RuntimeError(f"ambient {secret}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                coerce_value("secret", secret, MixedCredEnum, "SECRET", Field())

        err = exc_info.value
        assert err.value == SENSITIVE_MASK
        assert "Value must be one of the allowed sensitive values" in err.error_msg
        assert "secret-token-member" not in str(err)
        assert "plain-label-member" not in str(err)
        assert "TOKEN" not in str(err)
        assert "LABEL" not in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, secret)

    @pytest.mark.parametrize(
        ("field_type", "expected_fragment"),
        [
            pytest.param(str | int, "Union types with multiple non-None types", id="legacy-union"),
            pytest.param(
                str | int | None,
                "Union types with multiple non-None types",
                id="legacy-optional-union",
            ),
            pytest.param(frozenset[int], "Unsupported generic type", id="unsupported-generic"),
            pytest.param(object, "Unsupported type", id="unsupported-scalar"),
            pytest.param(
                Annotated[object, "secret-meta"],
                "Unsupported generic type",
                id="unsupported-annotated",
            ),
        ],
    )
    def test_direct_legacy_union_and_unsupported_types_mask_and_detach(
        self, field_type: Any, expected_fragment: str
    ) -> None:
        """Unsupported and legacy-union direct coercions mask sensitive inputs and detach chains."""
        secret = "hunter2-unsupported"

        try:
            raise RuntimeError(f"ambient {secret}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                coerce_value("secret", secret, field_type, "SECRET", Field(sensitive=True))

        err = exc_info.value
        assert err.value == SENSITIVE_MASK
        assert expected_fragment in err.error_msg
        assert "secret-meta" not in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, secret)


class TestSensitiveClassDefaultResolution:
    """Class-default resolution preserves and reuses effective sensitivity."""

    def test_sensitive_flag_survives_class_default_resolution(self) -> None:
        """`FieldInfo.with_class_defaults()` preserves `sensitive=True` on copied fields."""

        class Config(DotEnvConfig):
            interpolate_values = False
            token: str = Field(min_length=20, sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TOKEN": "${RAW_SECRET}"})

        err = exc_info.value
        assert err.value == "**********"
        assert "RAW_SECRET" not in str(err)

    def test_class_default_resolution_reuses_an_already_sensitive_field(self) -> None:
        field = Field(sensitive=True, finite=False)

        resolved = field.with_class_defaults(
            url_unquote=True,
            interpolate=True,
            inherited_sensitive=True,
        )

        assert resolved is field


class TestSensitiveDsnCarveOut:
    """DSN types keep their own redaction on runtime and error surfaces.

    ``sensitive=True`` adds no full-value masking there: URL passwords are
    redacted by the DSN type itself, URL-path credentials stay visible, and a
    coercion error's structured ``value`` keeps the raw input. ``describe()``
    and ``generate_env_example()`` fully mask a non-empty flagged DSN default;
    an exactly empty default renders unmasked.
    """

    @pytest.mark.parametrize(
        "field_type", [PostgresDsn, PostgresDsn | None], ids=["bare", "optional"]
    )
    @pytest.mark.parametrize("sensitive", [False, True], ids=["plain", "sensitive"])
    def test_repr_and_constraint_keep_url_password_redaction(
        self, field_type: Any, sensitive: bool
    ) -> None:
        """Bare and Optional DSNs keep their redaction on ``repr`` and constraint errors."""
        config_cls = _config_class(field_type, default=DSN_WITH_PASSWORD, sensitive=sensitive)

        rendered = repr(config_cls.load_from_dict({}))
        assert "hunter2-password" not in rendered
        assert "user:***@localhost" in rendered

        constrained_cls = _config_class(
            field_type,
            default=DSN_WITH_PASSWORD,
            choices=["postgresql://other"],
            sensitive=sensitive,
        )

        with pytest.raises(ConstraintViolationError) as exc_info:
            constrained_cls.load_from_dict({})

        err = exc_info.value
        assert isinstance(err.value, PostgresDsn)
        assert "hunter2-password" not in str(err)
        assert "user:***@localhost" in str(err)

    @pytest.mark.parametrize(
        "field_type", [PostgresDsn, PostgresDsn | None], ids=["bare", "optional"]
    )
    @pytest.mark.parametrize("sensitive", [False, True], ids=["plain", "sensitive"])
    def test_coercion_masks_value_and_keeps_dsn_diagnostic(
        self, field_type: Any, sensitive: bool
    ) -> None:
        """DSN coercion errors mask ``value`` while keeping the scheme/host diagnostic."""
        raw = "ftp://user:hunter2-password@host/db"
        config_cls = _config_class(field_type, sensitive=sensitive)

        with pytest.raises(TypeCoercionError) as exc_info:
            config_cls.load_from_dict({"SECRET": raw})

        err = exc_info.value
        assert isinstance(err.value, SecretStr)
        assert err.value.get_secret_value() == "**********"
        assert "hunter2-password" not in str(err)
        assert "URL scheme must be postgresql" in str(err)

    def test_sensitive_numeric_finiteness_violation_masks_value(self) -> None:
        """Non-finite values on a bounded sensitive numeric field mask the error value."""

        class Config(DotEnvConfig):
            threshold: float = Field(ge=0.0, sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"THRESHOLD": "inf"})

        err = exc_info.value
        assert err.constraint == "finite"
        assert err.value == "**********"
        assert "inf" not in str(err).lower()

    def test_sensitive_unbounded_numeric_under_a_strict_policy_masks_value(self) -> None:
        """The policy-driven finiteness check masks a sensitive field's value too."""

        class Config(DotEnvConfig):
            allow_non_finite = False
            threshold: float = Field(default=1.0, sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"THRESHOLD": "nan"})

        err = exc_info.value
        assert err.constraint == "finite"
        assert err.value == "**********"
        assert "nan" not in str(err).lower()

    def test_url_path_credentials_stay_visible(self) -> None:
        """Credentials in the URL path are outside the guarantee — use ``SecretStr``."""

        class Config(DotEnvConfig):
            hook: HttpUrl = Field(
                default="https://hooks.example.com/services/T000/B000/hunter2-path-token",
                sensitive=True,
            )

        rendered = repr(Config.load_from_dict({}))

        assert "hunter2-path-token" in rendered

    def test_describe_masks_flagged_default_and_redacts_plain_default(self) -> None:
        """The documentation surfaces mask a flagged default; a plain one keeps DSN redaction."""

        class Flagged(DotEnvConfig):
            db: PostgresDsn = Field(default=DSN_WITH_PASSWORD, sensitive=True)

        class Plain(DotEnvConfig):
            db: PostgresDsn = Field(default=DSN_WITH_PASSWORD)

        assert "<secret>" in Flagged.describe(output_format="table")
        assert "# DB=your_secret_here" in Flagged.generate_env_example()

        plain_example = Plain.generate_env_example()
        assert 'DB="postgresql://user:***@localhost/db"' in plain_example
        assert "hunter2-password" not in plain_example

    def test_describe_renders_empty_flagged_default_unmasked(self) -> None:
        """An empty flagged DSN default survives URL redaction as an empty string."""

        class Config(DotEnvConfig):
            db: PostgresDsn = Field(default="", sensitive=True)

        output = Config.generate_env_example()

        assert format_default(Config.get_fields()["db"][1], PostgresDsn) == '""'
        assert '# DB=""' in output
        assert "your_secret_here" not in output


class TestSensitiveValidatorPolicy:
    """``sensitive=True`` opts into the existing sensitive-validator masking."""

    def test_hook_failure_is_masked_without_chain(self) -> None:
        """A hook exception's text and the secret never reach the caller."""

        def boom(value: Any, ctx: ValidatorContext) -> Any:
            raise RuntimeError(f"leaked {value}")

        class Config(DotEnvConfig):
            token: str = Field(sensitive=True, validator=boom)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TOKEN": "hunter2-hook"})

        err = exc_info.value
        assert err.constraint == "validator=boom"
        assert err.error_msg == "validator=boom rejected the value"
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        _assert_no_secret(err, "hunter2-hook")
        _assert_no_secret(err, "leaked")

    def test_plain_str_result_stays_plain_str(self) -> None:
        """A successful hook's plain ``str`` result is not wrapped in ``SecretStr``."""

        class Config(DotEnvConfig):
            token: str = Field(sensitive=True, validator=lambda v, ctx: v.upper())

        config = Config.load_from_dict({"TOKEN": "hunter2-hook"})

        assert type(config.token) is str
        assert config.token == "HUNTER2-HOOK"

    def test_literal_hook_result_stays_plain_str(self) -> None:
        """A valid Literal result passes through without sensitive-type re-wrapping."""

        class Config(DotEnvConfig):
            token: Literal["hunter2-literal"] = Field(
                sensitive=True, validator=lambda value, ctx: value
            )

        config = Config.load_from_dict({"TOKEN": "hunter2-literal"})

        assert config.token == "hunter2-literal"
        assert type(config.token) is str

    def test_before_hook_failure_is_masked(self) -> None:
        """A before hook sees the raw plaintext, so its failure is masked too."""

        class Config(DotEnvConfig):
            token: str = Field(sensitive=True)

            @field_validator("token", mode="before")
            def reject(self, value: str, ctx: ValidatorContext) -> str:
                raise ValueError(f"bad raw {value}")

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"TOKEN": "hunter2-before"})

        err = exc_info.value
        assert err.constraint == "validator=reject"
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        _assert_no_secret(err, "hunter2-before")

    def test_wrong_typed_before_hook_result_is_masked(self) -> None:
        """A hook returning the wrong type does not expose the value it carried."""

        class Config(DotEnvConfig):
            token: str = Field(sensitive=True)

            @field_validator("token", mode="before")
            def shape(self, value: str, ctx: ValidatorContext) -> Any:
                return [value]

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"TOKEN": "hunter2-typed"})

        err = exc_info.value
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        _assert_no_secret(err, "hunter2-typed")


class TestSensitiveRepr:
    """``repr(config)`` and ``repr(FieldInfo)`` mask sensitive values."""

    def test_config_repr_masks_plain_value(self) -> None:
        """A present sensitive plain value renders as the plain mask string."""

        class Config(DotEnvConfig):
            token: str = Field(sensitive=True)
            other: str = Field(default="visible")

        config = Config.load_from_dict({"TOKEN": "hunter2-repr"})

        rendered = repr(config)
        assert "token='**********'" in rendered
        assert "hunter2-repr" not in rendered
        assert "other='visible'" in rendered
        # The runtime value is untouched and keeps its declared type.
        assert config.token == "hunter2-repr"
        assert type(config.token) is str

    def test_config_repr_keeps_none(self) -> None:
        """A ``None`` sensitive value renders as ``None``, not a mask."""

        class Config(DotEnvConfig):
            token: str | None = Field(sensitive=True, default=None)

        assert "token=None" in repr(Config.load_from_dict({}))

    def test_config_repr_keeps_secretstr_shape(self) -> None:
        """A ``SecretStr`` value keeps its own precise masked repr."""

        class Config(DotEnvConfig):
            token: SecretStr = Field()

        rendered = repr(Config.load_from_dict({"TOKEN": "hunter2-repr"}))
        assert "token=SecretStr('**********')" in rendered
        assert "hunter2-repr" not in rendered

    def test_field_info_repr_masks_default(self) -> None:
        """A sensitive literal default renders as ``default=<secret>``."""

        rendered = repr(FieldInfo(default="hunter2-default", sensitive=True))

        assert "hunter2-default" not in rendered
        assert "default=<secret>" in rendered
        assert "sensitive=True" in rendered

    def test_field_info_repr_leaves_plain_default_visible(self) -> None:
        """A non-sensitive field keeps the existing verbatim default rendering."""

        rendered = repr(FieldInfo(default="plain-default"))

        assert "default='plain-default'" in rendered
        assert "sensitive=True" not in rendered


class TestSensitiveDescribe:
    """``describe()`` and ``generate_env_example()`` mask sensitive defaults."""

    def test_every_text_format_masks_the_default(self) -> None:
        """Table, markdown, HTML, and dotenv render the masked default."""

        class Config(DotEnvConfig):
            token: str = Field(default="hunter2-default", sensitive=True)

        table = Config.describe(output_format="table")
        markdown = Config.describe(output_format="markdown")
        html = Config.describe(output_format="html")
        dotenv = Config.describe(output_format="dotenv")

        for rendered in (table, markdown, html, dotenv):
            assert "hunter2-default" not in rendered

        assert "<secret>" in table
        assert "<secret>" in markdown
        assert "&lt;secret&gt;" in html
        assert "# TOKEN=your_secret_here" in dotenv
        assert "sensitive" in table

    def test_json_describe_masks_default_and_constraint(self) -> None:
        """The JSON output keeps its shape and reports the sensitive constraint."""

        class Config(DotEnvConfig):
            token: str = Field(default="hunter2-default", sensitive=True)

        data = json.loads(Config.describe(output_format="json"))
        field = data["fields"][0]

        assert field["default"] == "<secret>"
        assert field["constraints"] == "sensitive"
        assert "sensitive" not in field  # no new FieldDescription key

    def test_declared_example_never_leaks_the_masked_default(self) -> None:
        """An author-declared placeholder is public by design, unlike the default."""

        class Config(DotEnvConfig):
            token: str = Field(default="hunter2", sensitive=True, example="SKPLACEHOLDER")

        documents = [
            Config.describe(output_format=output_format)
            for output_format in ("table", "markdown", "json", "html", "dotenv")
        ]
        documents.append(Config.generate_env_example())

        for document in documents:
            assert "SKPLACEHOLDER" in document
            assert "hunter2" not in document

    def test_sensitive_choices_never_render_as_constraints_or_repr(self) -> None:
        """Choice values receive the same masking as the sensitive default."""

        class Config(DotEnvConfig):
            token: str = Field(default="hunter2", choices=["hunter2"], sensitive=True)

        config = Config.load_from_dict({})
        assert list(config.iter_sensitive_values()) == ["hunter2"]
        (spec,) = Config.iter_fields()
        documents = {
            f"describe {output_format}": Config.describe(output_format=output_format)
            for output_format in ("table", "markdown", "json", "html", "dotenv")
        }
        documents.update(
            {
                "env example": Config.generate_env_example(),
                "spec repr": repr(spec),
                "field info repr": repr(spec.field_info),
            }
        )

        for surface, text in documents.items():
            assert "hunter2" not in text, surface

    def test_sensitive_literal_values_never_render_as_type_information(self) -> None:
        """Literal values receive the same masking as other sensitive defaults."""

        class Config(DotEnvConfig):
            token: Literal["hunter2"] = Field(default="hunter2", sensitive=True)

        config = Config.load_from_dict({})
        assert list(config.iter_sensitive_values()) == ["hunter2"]
        documents = {
            f"describe {output_format}": Config.describe(output_format=output_format)
            for output_format in ("table", "markdown", "json", "html", "dotenv")
        }
        documents["env example"] = Config.generate_env_example()

        for surface, text in documents.items():
            assert "hunter2" not in text, surface

    def test_required_field_keeps_plain_key_line(self) -> None:
        """A required sensitive field still renders the uncommented ``KEY=`` form."""

        class Config(DotEnvConfig):
            token: str = Field(sensitive=True)

        output = Config.generate_env_example()

        assert "TOKEN=\n" in output
        assert "# TOKEN=" not in output
        assert "your_secret_here" not in output

    def test_none_default_renders_none(self) -> None:
        """A ``None`` default is not a secret, so it renders as ``None``."""
        assert format_default(FieldInfo(default=None, sensitive=True), str) == "None"

    def test_format_constraints_appends_sensitive(self) -> None:
        """The flag is reported as a constraint."""
        assert format_constraints(FieldInfo(sensitive=True), field_type=str) == "sensitive"
        assert format_constraints(FieldInfo(min_length=8, sensitive=True)) == (
            "min_length=8, sensitive"
        )


class TestSensitiveEmptyDefaultDescribe:
    """Exactly empty sensitive defaults carry no secret material, so every
    describe surface renders them unmasked while masking stays strict for
    whitespace-only and non-empty defaults."""

    def test_empty_str_default_renders_unmasked_in_every_format(self) -> None:
        """Field(default='', sensitive=True) matches a plain empty str default."""

        class Config(DotEnvConfig):
            token: str = Field(default="", sensitive=True)

        table = Config.describe(output_format="table")
        markdown = Config.describe(output_format="markdown")
        html = Config.describe(output_format="html")
        dotenv = Config.describe(output_format="dotenv")
        data = json.loads(Config.describe(output_format="json"))

        assert '""' in table
        assert "<secret>" not in table
        assert '`""`' in markdown
        assert "<secret>" not in markdown
        assert "<span class='default'>&quot;&quot;</span>" in html
        assert "&lt;secret&gt;" not in html
        assert '# TOKEN=""' in dotenv
        assert "your_secret_here" not in dotenv
        assert "your_value_here" not in dotenv
        assert data["fields"][0]["default"] == '""'
        assert data["fields"][0]["constraints"] == "sensitive"

    def test_empty_str_default_factory_renders_unmasked_in_env_example(self) -> None:
        """A factory returning the empty string renders like a literal empty default."""

        class Config(DotEnvConfig):
            token: str = Field(default_factory=lambda: "", sensitive=True)

        output = Config.generate_env_example()

        assert '# TOKEN=""' in output
        assert "your_secret_here" not in output
        assert "your_value_here" not in output

    @pytest.mark.parametrize("default", ["", SecretStr("")], ids=["plain-str", "secretstr"])
    def test_empty_secretstr_default_renders_unmasked(self, default: object) -> None:
        """An empty SecretStr field default renders as the empty string."""

        config_cls = _config_class(SecretStr, default=default)

        output = config_cls.generate_env_example()

        field_info = config_cls.get_fields()["secret"][1]
        assert format_default(field_info, SecretStr) == '""'
        assert '# SECRET=""' in output
        assert "your_secret_here" not in output

    @pytest.mark.parametrize("default", ["   ", SecretStr("   ")], ids=["str", "secretstr"])
    def test_whitespace_only_default_stays_masked(self, default: object) -> None:
        """Whitespace-only defaults carry secret material and stay masked."""

        field_type = SecretStr if isinstance(default, SecretStr) else str
        config_cls = _config_class(field_type, default=default, sensitive=True)

        output = config_cls.generate_env_example()

        assert "<secret>" in config_cls.describe(output_format="table")
        assert "# SECRET=your_secret_here" in output

    def test_empty_sensitive_collection_default_renders_empty(self) -> None:
        """An empty sensitive list renders '' like list[SecretStr] does."""

        class Config(DotEnvConfig):
            tokens: list[str] = Field(default_factory=list, sensitive=True)

        output = Config.generate_env_example()

        assert "# TOKENS=" in output
        assert "<secret>" not in output
        assert "your_secret_here" not in output

    def test_repr_surfaces_keep_masking_empty_sensitive_values(self) -> None:
        """``repr`` keeps masking sensitive defaults and runtime values, including ''."""

        class Config(DotEnvConfig):
            token: str = Field(default="", sensitive=True)

        assert "default=<secret>" in repr(FieldInfo(default="", sensitive=True))
        assert "token='**********'" in repr(Config.load_from_dict({}))


class TestNestedSensitiveSectionLoadErrors:
    """A leaf failure inside a `Field(sensitive=True)` section stays masked.

    The enclosing mount decides the visibility of every leaf below it, on the
    same load paths a leaf-level `Field(sensitive=True)` already covers.
    """

    def test_coercion_error_is_masked(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_COERCE_CREDS_"
            token: int = Field()

        class App(DotEnvConfig):
            env_prefix = "NSS_COERCE_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        with pytest.raises(TypeCoercionError) as exc_info:
            App.load_from_dict({"NSS_COERCE_CREDS_TOKEN": "hunter2-coerce"})

        assert_secret_absent_from_chain(exc_info.value, "hunter2-coerce")
        assert exc_info.value.value == SENSITIVE_MASK
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_constraint_error_is_masked(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_CONSTRAINT_CREDS_"
            token: str = Field(min_length=40)

        class App(DotEnvConfig):
            env_prefix = "NSS_CONSTRAINT_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            App.load_from_dict({"NSS_CONSTRAINT_CREDS_TOKEN": "hunter2-short"})

        assert exc_info.value.constraint == "min_length=40"
        assert_secret_absent_from_chain(exc_info.value, "hunter2-short")

    def test_inline_validator_error_is_masked(self) -> None:
        def reject_with_value(value: str, ctx: ValidatorContext) -> str:
            raise ValueError(f"bad token {value}")

        class Creds(DotEnvConfig):
            env_prefix = "NSS_INLINE_CREDS_"
            token: str = Field(validator=reject_with_value)

        class App(DotEnvConfig):
            env_prefix = "NSS_INLINE_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            App.load_from_dict({"NSS_INLINE_CREDS_TOKEN": "hunter2-inline"})

        assert_secret_absent_from_chain(exc_info.value, "hunter2-inline")

    def test_before_hook_error_is_masked(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_BEFORE_CREDS_"
            token: str = Field()

            @field_validator("token", mode="before")
            def reject_raw(self, value: str, ctx: ValidatorContext) -> str:
                raise ValueError(f"bad raw {value}")

        class App(DotEnvConfig):
            env_prefix = "NSS_BEFORE_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            App.load_from_dict({"NSS_BEFORE_CREDS_TOKEN": "hunter2-before"})

        assert_secret_absent_from_chain(exc_info.value, "hunter2-before")

    def test_after_hook_error_is_masked(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_AFTER_CREDS_"
            token: str = Field()

            @field_validator("token")
            def reject_resolved(self, value: str, ctx: ValidatorContext) -> str:
                raise ValueError(f"bad value {value}")

        class App(DotEnvConfig):
            env_prefix = "NSS_AFTER_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        with pytest.raises(ConstraintViolationError) as exc_info:
            App.load_from_dict({"NSS_AFTER_CREDS_TOKEN": "hunter2-after"})

        assert_secret_absent_from_chain(exc_info.value, "hunter2-after")

    def test_path_error_is_masked(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_PATH_CREDS_"
            key_file: Path = Field(require_exists=True)

        class App(DotEnvConfig):
            env_prefix = "NSS_PATH_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        with pytest.raises(TypeCoercionError) as exc_info:
            App.load_from_dict({"NSS_PATH_CREDS_KEY_FILE": "/nonexistent/hunter2-dir/key.pem"})

        assert_secret_absent_from_chain(exc_info.value, "hunter2-dir")

    def test_interpolated_default_error_is_masked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_TEMPLATE_CREDS_"
            port: int = Field(default="${NSS_TEMPLATE_SEED}")

        class App(DotEnvConfig):
            env_prefix = "NSS_TEMPLATE_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        monkeypatch.setenv("NSS_TEMPLATE_SEED", "hunter2-template")
        with pytest.raises(TypeCoercionError) as exc_info:
            App.load_from_dict({})

        # Without the mount's sensitivity the reported value is the unresolved
        # template, so the mask here is what the propagation buys.
        assert exc_info.value.value == SENSITIVE_MASK
        assert_secret_absent_from_chain(exc_info.value, "hunter2-template")

    def test_optional_and_multi_level_sections_are_masked(self) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "NSS_DEEP_INNER_"
            token: int = Field()

        class Middle(DotEnvConfig):
            env_prefix = "NSS_DEEP_MIDDLE_"
            inner: Inner = Field(default_factory=Inner)

        class OptionalSection(DotEnvConfig):
            env_prefix = "NSS_DEEP_OPTIONAL_"
            token: int = Field()

        class App(DotEnvConfig):
            env_prefix = "NSS_DEEP_"
            middle: Middle = Field(default_factory=Middle, sensitive=True)

        class OptionalApp(DotEnvConfig):
            env_prefix = "NSS_DEEP_OPT_"
            optional: OptionalSection | None = Field(default=None, sensitive=True)

        with pytest.raises(TypeCoercionError) as exc_info:
            App.load_from_dict({"NSS_DEEP_INNER_TOKEN": "hunter2-deep"})
        assert_secret_absent_from_chain(exc_info.value, "hunter2-deep")

        with pytest.raises(TypeCoercionError) as exc_info:
            OptionalApp.load_from_dict({"NSS_DEEP_OPTIONAL_TOKEN": "hunter2-optional"})
        assert_secret_absent_from_chain(exc_info.value, "hunter2-optional")

    def test_public_sibling_and_standalone_loads_stay_unmasked(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_VISIBLE_CREDS_"
            token: int = Field()

        class App(DotEnvConfig):
            env_prefix = "NSS_VISIBLE_"
            creds: Creds = Field(default_factory=Creds)

        with pytest.raises(TypeCoercionError) as exc_info:
            App.load_from_dict({"NSS_VISIBLE_CREDS_TOKEN": "visible-sibling"})
        assert "visible-sibling" in str(exc_info.value)

        with pytest.raises(TypeCoercionError) as exc_info:
            Creds.load_from_dict({"NSS_VISIBLE_CREDS_TOKEN": "visible-standalone"})
        assert "visible-standalone" in str(exc_info.value)


class TestNestedSensitiveSectionRepr:
    """A section instance keeps its mount's secrecy when rendered directly."""

    def test_direct_child_repr_masks_every_field(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_REPR_CREDS_"
            token: str = Field()
            labels: list[str] = Field(default_factory=list)

        class App(DotEnvConfig):
            env_prefix = "NSS_REPR_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)
            public_creds: Creds = Field(default_factory=Creds)

        app = App.load_from_dict(
            {"NSS_REPR_CREDS_TOKEN": "hunter2-child", "NSS_REPR_CREDS_LABELS": "a,b"}
        )

        assert (
            repr(app)
            == "App(creds='**********', public_creds=Creds(token='hunter2-child', labels=['a', 'b']))"
        )
        assert repr(app.creds) == "Creds(token='**********', labels='**********')"
        # The runtime values are untouched.
        assert app.creds.token == "hunter2-child"
        assert app.creds.labels == ["a", "b"]
        # A public sibling mount and a standalone instance stay readable.
        assert "hunter2-child" in repr(app.public_creds)
        assert "hunter2-child" in repr(
            app.creds.__class__.load_from_dict({"NSS_REPR_CREDS_TOKEN": "hunter2-child"})
        )

    def test_a_self_masking_leaf_keeps_its_own_repr(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_REPR_SECRET_CREDS_"
            token: SecretStr = Field()

        class App(DotEnvConfig):
            env_prefix = "NSS_REPR_SECRET_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        app = App.load_from_dict({"NSS_REPR_SECRET_CREDS_TOKEN": "hunter2-secretstr"})

        assert repr(app.creds) == "Creds(token=SecretStr('**********'))"
        assert "hunter2-secretstr" not in repr(app.creds)

    def test_a_grafted_child_stays_masked_in_its_new_parent(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_GRAFT_CREDS_"
            token: str = Field(default="graft-secret")

        class SecretRoot(DotEnvConfig):
            env_prefix = "NSS_GRAFT_SECRET_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        class PublicRoot(DotEnvConfig):
            env_prefix = "NSS_GRAFT_PUBLIC_"
            creds: Creds | None = Field(default=None)

        secret = SecretRoot.load_from_dict({})
        public = PublicRoot.load_from_dict({})
        public.creds = secret.creds

        assert repr(public) == "PublicRoot(creds=Creds(token='**********'))"
        assert "graft-secret" not in repr(public.creds)


class TestInactiveOptionalSensitiveSectionDefaults:
    """An inactive sensitive section masks the default instance it resolves.

    Its `default` or `default_factory` may hand back an instance the config
    does not own, so the section marks an owned copy instead of the shared
    object.
    """

    def test_a_preloaded_literal_default_is_masked_without_mutating_it(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_DEFAULT_CREDS_"
            token: str = Field(default="preloaded-secret")

        preloaded = Creds.load_from_dict({})

        class App(DotEnvConfig):
            env_prefix = "NSS_DEFAULT_"
            creds: Creds | None = Field(default=preloaded, sensitive=True)

        app = App.load_from_dict({})
        assert app.creds is not None

        assert repr(app.creds) == "Creds(token='**********')"
        assert list(app.creds.iter_sensitive_values()) == ["preloaded-secret"]
        assert "preloaded-secret" in repr(preloaded)
        assert list(preloaded.iter_sensitive_values()) == []

    def test_a_bare_factory_is_hydrated_from_defaults_and_masked(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_BARE_CREDS_"
            token: str = Field(default="factory-default")

        class App(DotEnvConfig):
            env_prefix = "NSS_BARE_"
            creds: Creds | None = Field(default_factory=Creds, sensitive=True)

        app = App.load_from_dict({})

        assert app.creds is not None
        assert app.creds.is_loaded is True
        assert app.creds.token == "factory-default"
        assert repr(app.creds) == "Creds(token='**********')"

    def test_a_shared_bare_factory_is_hydrated_only_on_the_sensitive_copy(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_SHARED_BARE_CREDS_"
            token: str = Field(default="shared-bare-secret")

        shared = Creds()

        class App(DotEnvConfig):
            env_prefix = "NSS_SHARED_BARE_"
            creds: Creds | None = Field(default_factory=lambda: shared, sensitive=True)

        app = App.load_from_dict({})

        assert app.creds is not None
        assert app.creds is not shared
        assert app.creds.is_loaded is True
        assert repr(app.creds) == "Creds(token='**********')"
        assert list(app.creds.iter_sensitive_values()) == ["shared-bare-secret"]
        assert shared.is_loaded is False
        assert shared.token is None
        assert repr(shared) == "Creds(token=None)"

    def test_a_shared_singleton_factory_is_cloned_and_left_untouched(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_SHARED_CREDS_"
            token: str = Field(default="shared-secret")
            labels: list[str] = Field(default_factory=lambda: ["shared-label"])

        shared = Creds.load_from_dict({})
        # A factory's instance may carry attributes the config cannot
        # deep-copy; marking it sensitive must not require doing so.
        cast(Any, shared).lock = threading.Lock()

        class App(DotEnvConfig):
            env_prefix = "NSS_SHARED_"
            creds: Creds | None = Field(default_factory=lambda: shared, sensitive=True)
            public_creds: Creds | None = Field(default_factory=lambda: shared)

        app = App.load_from_dict({})

        # A non-sensitive factory keeps returning its exact instance.
        assert app.public_creds is shared
        # The sensitive mount gets its own copy, so the shared instance and
        # the public sibling that mounts it stay readable and unmarked.
        assert app.creds is not None
        assert app.creds is not shared
        assert repr(app.creds) == "Creds(token='**********', labels='**********')"
        assert list(app.creds.iter_sensitive_values()) == ["shared-secret", "shared-label"]
        assert "shared-secret" in repr(shared)
        assert list(shared.iter_sensitive_values()) == []
        assert app.public_creds is not None
        assert list(app.public_creds.iter_sensitive_values()) == []

        # The owned copy keeps the mount's secrecy through direct operations.
        assert repr(app.creds.reload(read_dotfiles=False, read_environ=False)) == (
            "Creds(token='**********', labels='**********')"
        )
        overridden = app.creds.with_overrides(token="override-secret")
        assert repr(overridden) == "Creds(token='**********', labels='**********')"
        assert list(overridden.iter_sensitive_values()) == ["override-secret", "shared-label"]
        assert "shared-secret" in repr(shared)

    def test_a_failed_clone_does_not_finalize_a_shared_custom_resource(self) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class UncopyableValue:
            def __deepcopy__(self, memo: dict[int, Any]) -> None:
                raise TypeError("value cannot be copied")

        class Creds(DotEnvConfig):
            env_prefix = "NSS_CLONE_CLEANUP_CREDS_"
            payload: Any = Field(default_factory=UncopyableValue)

            def __init__(self) -> None:
                self.resource: Resource | None = None

            def __del__(self) -> None:
                resource = getattr(self, "resource", None)
                if resource is not None:
                    resource.close()

        shared = Creds.load_from_dict({})
        resource = Resource()
        shared.resource = resource

        class App(DotEnvConfig):
            env_prefix = "NSS_CLONE_CLEANUP_"
            creds: Creds | None = Field(default_factory=lambda: shared, sensitive=True)

        with pytest.raises(TypeError, match="value cannot be copied"):
            App.load_from_dict({})
        gc.collect()

        assert resource.closed is False

    def test_failed_hydration_does_not_finalize_a_shared_custom_resource(self) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class Creds(DotEnvConfig):
            env_prefix = "NSS_HYDRATION_CLEANUP_CREDS_"
            port: int = Field(default="not-an-int")

            def __init__(self) -> None:
                self.resource: Resource | None = None

            def __del__(self) -> None:
                resource = getattr(self, "resource", None)
                if resource is not None:
                    resource.close()

        shared = Creds()
        resource = Resource()
        shared.resource = resource

        class App(DotEnvConfig):
            env_prefix = "NSS_HYDRATION_CLEANUP_"
            creds: Creds | None = Field(default_factory=lambda: shared, sensitive=True)

        with pytest.raises(TypeCoercionError):
            App.load_from_dict({})
        gc.collect()

        assert resource.closed is False

    def test_a_bare_class_factory_keeps_its_own_resource_open(self) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        init_calls = 0

        class Creds(DotEnvConfig):
            env_prefix = "NSS_OWNED_RESOURCE_CREDS_"
            token: str = Field(default="factory-secret")

            def __init__(self) -> None:
                nonlocal init_calls
                init_calls += 1
                self.resource = Resource()

            def __del__(self) -> None:
                resource = getattr(self, "resource", None)
                if resource is not None:
                    resource.close()

        class App(DotEnvConfig):
            env_prefix = "NSS_OWNED_RESOURCE_"
            creds: Creds | None = Field(default_factory=Creds, sensitive=True)

        app = App.load(read_dotfiles=False, read_environ=False)
        gc.collect()

        assert init_calls == 1
        assert app.creds is not None
        assert app.creds.resource.closed is False
        assert repr(app.creds) == "Creds(token='**********')"
        assert list(app.creds.iter_sensitive_values()) == ["factory-secret"]

    def test_collecting_an_owned_copy_does_not_finalize_a_shared_custom_resource(self) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class Creds(DotEnvConfig):
            env_prefix = "NSS_GC_CLEANUP_CREDS_"
            token: str = Field(default="shared-secret")

            def __init__(self) -> None:
                self.resource: Resource | None = None

            def __del__(self) -> None:
                resource = getattr(self, "resource", None)
                if resource is not None:
                    resource.close()

        shared = Creds.load_from_dict({})
        resource = Resource()
        shared.resource = resource

        class App(DotEnvConfig):
            env_prefix = "NSS_GC_CLEANUP_"
            creds: Creds | None = Field(default_factory=lambda: shared, sensitive=True)

        app = App.load(read_dotfiles=False, read_environ=False)
        assert app.creds is not None
        assert app.creds is not shared
        assert repr(app.creds) == "Creds(token='**********')"

        copy_ref = weakref.ref(app.creds)
        del app
        gc.collect()

        assert copy_ref() is None
        assert resource.closed is False
        assert shared.resource is resource

    @pytest.mark.parametrize("loader", ["load_from_dict", "load"])
    def test_a_later_load_failure_does_not_finalize_a_shared_custom_resource(
        self, loader: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class Creds(DotEnvConfig):
            env_prefix = "NSS_SIBLING_CLEANUP_CREDS_"
            token: str = Field(default="shared-secret")

            def __init__(self) -> None:
                self.resource: Resource | None = None

            def __del__(self) -> None:
                resource = getattr(self, "resource", None)
                if resource is not None:
                    resource.close()

        shared = Creds.load_from_dict({})
        resource = Resource()
        shared.resource = resource

        class App(DotEnvConfig):
            env_prefix = "NSS_SIBLING_CLEANUP_"
            creds: Creds | None = Field(default_factory=lambda: shared, sensitive=True)
            port: int = Field()

        with pytest.raises(TypeCoercionError):
            if loader == "load_from_dict":
                App.load_from_dict({"NSS_SIBLING_CLEANUP_PORT": "not-an-int"})
            else:
                monkeypatch.setenv("NSS_SIBLING_CLEANUP_PORT", "not-an-int")
                App.load(read_dotfiles=False)
        gc.collect()

        assert resource.closed is False

    @pytest.mark.parametrize("loader", ["load_from_dict", "load"])
    def test_a_detached_clone_does_not_finalize_a_shared_custom_resource(self, loader: str) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class Creds(DotEnvConfig):
            env_prefix = "NSS_DETACH_CLEANUP_CREDS_"
            token: str = Field(default="shared-secret")

            def __init__(self) -> None:
                self.resource: Resource | None = None

            def __del__(self) -> None:
                resource = getattr(self, "resource", None)
                if resource is not None:
                    resource.close()

        shared = Creds.load_from_dict({})
        resource = Resource()
        shared.resource = resource

        class App(DotEnvConfig):
            env_prefix = "NSS_DETACH_CLEANUP_"
            creds: Creds | None = Field(default_factory=lambda: shared, sensitive=True)

            def post_load(self) -> None:
                self.creds = None

        if loader == "load_from_dict":
            app = App.load_from_dict({})
        else:
            app = App.load(read_dotfiles=False, read_environ=False)
        gc.collect()

        assert app.creds is None
        assert resource.closed is False

    def test_a_shared_nested_tree_is_cloned_once_and_masked(self) -> None:
        class Leaf(DotEnvConfig):
            env_prefix = "NSS_TREE_LEAF_"
            token: str = Field(default="leaf-secret")

        class Tree(DotEnvConfig):
            env_prefix = "NSS_TREE_"
            first: Leaf | None = Field(default_factory=lambda: leaf)
            second: Leaf | None = Field(default_factory=lambda: leaf)

        leaf = Leaf.load_from_dict({})
        tree = Tree.load_from_dict({})
        assert tree.first is leaf
        assert tree.second is leaf

        class App(DotEnvConfig):
            env_prefix = "NSS_TREE_APP_"
            tree: Tree | None = Field(default_factory=lambda: tree, sensitive=True)

        app = App.load_from_dict({})

        assert app.tree is not tree
        assert app.tree is not None
        # The copy preserves the shared leaf as one object, so marking it
        # sensitive covers both references without copying it twice.
        assert app.tree.first is app.tree.second
        assert app.tree.first is not leaf
        assert app.tree.first is not None
        assert repr(app.tree.first) == "Leaf(token='**********')"
        assert "leaf-secret" in repr(leaf)
        assert list(leaf.iter_sensitive_values()) == []

    def test_a_factory_instance_with_a_hook_replaced_section_still_loads(self) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "NSS_REPLACED_INNER_"
            token: str = Field(default="inner-secret")

        class Creds(DotEnvConfig):
            env_prefix = "NSS_REPLACED_CREDS_"
            token: str = Field(default="outer-secret")
            inner: Inner | None = Field(default=None)

        preloaded = Creds.load_from_dict({})
        # A `post_load()` hook may replace a section attribute, so a factory's
        # instance can hold a value the clone must not walk as a section.
        preloaded.inner = cast(Any, "replaced-by-hook")

        class App(DotEnvConfig):
            env_prefix = "NSS_REPLACED_"
            creds: Creds | None = Field(default_factory=lambda: preloaded, sensitive=True)

        app = App.load_from_dict({})

        assert app.creds is not None
        assert repr(app.creds) == "Creds(token='**********', inner='**********')"
        assert list(app.creds.iter_sensitive_values()) == ["outer-secret"]

    @pytest.mark.parametrize(
        "preloaded", [False, True], ids=["unloaded_literal", "preloaded_literal"]
    )
    def test_a_literal_default_does_not_close_a_live_file_descriptor(self, preloaded: bool) -> None:
        r_fd, w_fd = os.pipe()
        try:

            class FdHandle:
                def __init__(self, fd: int) -> None:
                    self.fd = fd
                    self.closed = False

                def close(self) -> None:
                    if not self.closed:
                        self.closed = True
                        os.close(self.fd)

            class Creds(DotEnvConfig):
                env_prefix = "NSS_LITERAL_FD_CREDS_"
                token: str = Field(default="literal-fd-secret")

                def __init__(self) -> None:
                    self.handle: FdHandle | None = None

                def __del__(self) -> None:
                    handle = getattr(self, "handle", None)
                    if handle is not None:
                        handle.close()

            default_creds = Creds.load_from_dict({}) if preloaded else Creds()
            handle = FdHandle(r_fd)
            default_creds.handle = handle

            class App(DotEnvConfig):
                env_prefix = "NSS_LITERAL_FD_"
                creds: Creds | None = Field(default=default_creds, sensitive=True)

            app = App.load_from_dict({})
            assert app.creds is not None
            assert app.creds is not default_creds
            assert not hasattr(app.creds, "handle")
            assert repr(app.creds) == "Creds(token='**********')"
            assert list(app.creds.iter_sensitive_values()) == ["literal-fd-secret"]
            assert os.fstat(r_fd).st_ino >= 0

            app.reload(read_dotfiles=False, read_environ=False)
            gc.collect()
            assert os.fstat(r_fd).st_ino >= 0

            copy_ref = weakref.ref(app.creds)
            del app
            gc.collect()
            assert copy_ref() is None
            assert handle.closed is False
            assert os.fstat(r_fd).st_ino >= 0

            # Detach before cleanup so the finally block owns closing the pipe.
            default_creds.handle = None
            handle.closed = True
        finally:
            os.close(r_fd)
            os.close(w_fd)

    def test_factory_dispatch_distinguishes_bare_class_from_custom_callable(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSS_DISPATCH_CREDS_"
            token: str = Field(default="dispatch-secret")

            def __init__(self) -> None:
                self.marker = "from-init"

        class ClassFactoryApp(DotEnvConfig):
            env_prefix = "NSS_DISPATCH_CLASS_"
            creds: Creds | None = Field(default_factory=Creds, sensitive=True)

        class LambdaFactoryApp(DotEnvConfig):
            env_prefix = "NSS_DISPATCH_LAMBDA_"
            creds: Creds | None = Field(default_factory=lambda: Creds(), sensitive=True)

        class_app = ClassFactoryApp.load_from_dict({})
        assert class_app.creds is not None
        assert class_app.creds.marker == "from-init"
        assert repr(class_app.creds) == "Creds(token='**********')"

        inactive_lambda_app = LambdaFactoryApp.load_from_dict({})
        assert inactive_lambda_app.creds is not None
        assert not hasattr(inactive_lambda_app.creds, "marker")
        assert repr(inactive_lambda_app.creds) == "Creds(token='**********')"

        active_lambda_app = LambdaFactoryApp.load_from_dict(
            {"NSS_DISPATCH_CREDS_TOKEN": "active-secret"}
        )
        assert active_lambda_app.creds is not None
        assert active_lambda_app.creds.marker == "from-init"
        assert active_lambda_app.creds.token == "active-secret"
        assert repr(active_lambda_app.creds) == "Creds(token='**********')"

    def test_guarded_finalizer_emits_no_unraisable_exceptions_across_copy_lifecycle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class UncopyableValue:
            def __deepcopy__(self, memo: dict[int, Any]) -> None:
                raise TypeError("cannot deepcopy payload")

        class GuardedCreds(DotEnvConfig):
            env_prefix = "NSS_GUARDED_DEL_CREDS_"
            token: str = Field(default="guarded-secret")

            def __init__(self) -> None:
                self.resource = Resource()

            def __del__(self) -> None:
                resource = getattr(self, "resource", None)
                if resource is not None:
                    resource.close()

        class FailingCreds(DotEnvConfig):
            env_prefix = "NSS_GUARDED_FAIL_CREDS_"
            payload: Any = Field(default_factory=UncopyableValue)

            def __init__(self) -> None:
                self.resource = Resource()

            def __del__(self) -> None:
                resource = getattr(self, "resource", None)
                if resource is not None:
                    resource.close()

        shared = GuardedCreds.load_from_dict({})
        failing_shared = FailingCreds.load_from_dict({})

        class App(DotEnvConfig):
            env_prefix = "NSS_GUARDED_DEL_"
            creds: GuardedCreds | None = Field(default_factory=lambda: shared, sensitive=True)

        class FailingApp(DotEnvConfig):
            env_prefix = "NSS_GUARDED_FAIL_"
            creds: FailingCreds | None = Field(
                default_factory=lambda: failing_shared, sensitive=True
            )

        unraisable: list[sys.UnraisableHookArgs] = []
        monkeypatch.setattr(sys, "unraisablehook", unraisable.append)

        app = App.load(read_dotfiles=False, read_environ=False)
        assert app.creds is not None
        app.reload(read_dotfiles=False, read_environ=False)
        copy_ref = weakref.ref(app.creds)
        del app
        gc.collect()
        assert copy_ref() is None

        with pytest.raises(TypeError, match="cannot deepcopy payload"):
            FailingApp.load_from_dict({})
        gc.collect()

        assert unraisable == []
        assert shared.resource.closed is False
        assert failing_shared.resource.closed is False

    def test_schema_only_copy_preserves_slotted_and_bound_none_declared_fields(self) -> None:
        class BaseCreds(DotEnvConfig):
            env_prefix = "NSS_SLOTTED_CREDS_"
            token: str = Field(default="slotted-secret")
            optional_note: str | None = Field(default=None)

        class SlottedCreds(BaseCreds):
            __slots__ = ("custom_slot", "token")

        shared = SlottedCreds.load_from_dict({})
        shared.custom_slot = "outside-schema"
        assert "token" not in shared.__dict__
        assert "optional_note" in shared.__dict__
        assert shared.optional_note is None

        class App(DotEnvConfig):
            env_prefix = "NSS_SLOTTED_"
            creds: SlottedCreds | None = Field(default_factory=lambda: shared, sensitive=True)

        app = App.load_from_dict({})
        assert app.creds is not None
        assert app.creds is not shared
        assert app.creds.token == "slotted-secret"
        assert "optional_note" in app.creds.__dict__
        assert app.creds.optional_note is None
        assert not hasattr(app.creds, "custom_slot")
        assert repr(app.creds) == "SlottedCreds(token='**********', optional_note=None)"
        assert list(app.creds.iter_sensitive_values()) == ["slotted-secret"]


class TestSensitiveOptIn:
    """Without the flag, every surface keeps its existing plaintext behaviour."""

    def test_non_sensitive_field_stays_visible(self) -> None:
        """Errors, repr, and describe keep reporting the plaintext by default."""

        class Config(DotEnvConfig):
            token: str = Field(default="plain-value", min_length=100)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        assert exc_info.value.value == "plain-value"
        assert "plain-value" in str(exc_info.value)
        assert "plain-value" in repr(FieldInfo(default="plain-value"))
        assert "plain-value" in Config.describe(output_format="table")


class _JourneyCredentials(DotEnvConfig):
    """The credential section the journey mounts both publicly and sensitively."""

    env_prefix = "ANS_CREDS_"
    api_token: str = Field(default="unset-api-token", min_length=8)
    role: Literal["reader", "writer"] = Field(default="reader")


class _JourneyAudit(DotEnvConfig):
    """An optional audit section whose factory hands back a shared singleton."""

    env_prefix = "ANS_AUDIT_"
    sink_url: str = Field(default="http://127.0.0.1:9090/sink")


type _JourneyAuditAlias = _JourneyAudit


class _JourneyService(DotEnvConfig):
    """The deepest section of the journey's multi-level mount."""

    env_prefix = "ANS_STACK_SERVICE_"
    healthcheck_token: str = Field(default="unset-healthcheck-token")


class _JourneyStack(DotEnvConfig):
    """The middle section of the journey's multi-level mount."""

    env_prefix = "ANS_STACK_"
    region: str = Field(default="unset-region")
    service: _JourneyService = Field(default_factory=_JourneyService)


# The audit factory's singleton: pre-populated, so the sensitive mount must
# mark an owned copy instead of mutating the shared object in place.
_SHARED_AUDIT = _JourneyAudit.load_from_dict(
    {"ANS_AUDIT_SINK_URL": "https://audit-shared.internal/sink"}
)


def _shared_audit() -> _JourneyAudit:
    return _SHARED_AUDIT


class _JourneyApp(DotEnvConfig):
    """One deployment combining every nested sensitive-mount shape."""

    env_prefix = "ANS_"
    env_name: str = Field(default="local")
    creds: _JourneyCredentials = Field(default_factory=_JourneyCredentials, sensitive=True)
    public_creds: _JourneyCredentials = Field(default_factory=_JourneyCredentials)
    audit: _JourneyAuditAlias | None = Field(default_factory=_shared_audit, sensitive=True)
    stack: _JourneyStack = Field(default_factory=_JourneyStack, sensitive=True)


JOURNEY_LIVE_SECRETS = frozenset(
    {
        "live-api-token-4c2f",
        "live-healthcheck-token-9b7",
        "https://audit-shared.internal/sink",
    }
)

# What the deployment writes into its `.env`. The audit section stays unset,
# so it resolves the shared factory singleton on the sensitive copy.
JOURNEY_DEPLOYMENT = {
    "ANS_ENV_NAME": "prod",
    "ANS_CREDS_API_TOKEN": "live-api-token-4c2f",
    "ANS_CREDS_ROLE": "writer",
    "ANS_STACK_REGION": "eu-west-1",
    "ANS_STACK_SERVICE_HEALTHCHECK_TOKEN": "live-healthcheck-token-9b7",
}


# What a sensitive-mount child instance renders like, wherever it is asserted.
_MASKED_CREDS_REPR = "_JourneyCredentials(api_token='**********', role='**********')"


def _write_deployment(tmp_path: Path, **extra: str) -> Path:
    """Write the deployment's `.env`, plus any extra variable overrides."""
    values = {**JOURNEY_DEPLOYMENT, **extra}
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(f"{name}={value}" for name, value in values.items()) + "\n",
        encoding="utf-8",
    )
    return env_file


@dataclass(frozen=True)
class _JourneyDeployment:
    """What one assembled deployment produced: its template and loaded app."""

    template: str
    app: _JourneyApp


@pytest.fixture
def journey(tmp_path: Path) -> _JourneyDeployment:
    """Document, deploy, and load the assembled application end to end.

    The shared act behind the assembled tests: generate the `.env.example`
    template, write the deployment's `.env`, and load the app through the real
    `load()` entry point with its recorded `env_dir`, so `reload()` replays the
    same deployment.
    """
    template = _JourneyApp.generate_env_example(line_ending="\n")
    _write_deployment(tmp_path)
    return _JourneyDeployment(template, _JourneyApp.load(env_dir=tmp_path))


class TestAssembledNestedSensitiveSections:
    """One deployment proves every surface agrees on the same sensitive mounts.

    The `journey` fixture loads one config graph that combines all five mount
    shapes — a plain sensitive mount, its public sibling reusing the same
    section class, a PEP 695-aliased optional mount with a shared
    `default_factory`, and a multi-level mount — through the real `load()`
    entry point. Each test then checks one surface's view of that same loaded
    graph against the schema, so a cross-surface mismatch fails here even when
    every per-surface suite stays green.
    """

    def test_the_template_publishes_exactly_the_schema_variables(
        self, journey: _JourneyDeployment
    ) -> None:
        published = generated_keys(journey.template)
        schema_vars = {spec.env_var for spec in _JourneyApp.iter_fields()}

        assert published == schema_vars
        assert set(JOURNEY_DEPLOYMENT) <= published

    def test_the_template_tightens_the_shared_variable_and_masks_the_mounts(
        self, journey: _JourneyDeployment
    ) -> None:
        # The public sibling shares the sensitive mount's env vars, so the
        # template renders one tightened entry rather than a readable copy.
        assert generated_value(journey.template, "ANS_CREDS_API_TOKEN") == "your_secret_here"
        assert generated_value(journey.template, "ANS_CREDS_ROLE") == "your_secret_here"
        assert "Literal[<secret>, <secret>]" in journey.template
        assert "min_length=8, sensitive" in journey.template
        # The plain root leaf stays readable.
        assert generated_value(journey.template, "ANS_ENV_NAME") == '"local"'

    def test_describe_and_the_schema_agree_on_every_leaf(self, journey: _JourneyDeployment) -> None:
        rows = {row.field_name: row for row in _JourneyApp.describe_fields()}
        sensitivity = {spec.dotted_name: spec.sensitive for spec in _JourneyApp.iter_fields()}

        assert set(rows) == set(sensitivity)
        for name, sensitive in sensitivity.items():
            constraints = rows[name].constraints.split(", ")
            assert ("sensitive" in constraints) is sensitive, name

        # The sensitive mounts mask their defaults and members; the public
        # sibling and the section class on its own stay readable.
        assert rows["creds.api_token"].default == "<secret>"
        assert rows["creds.role"].type_name == "Literal[<secret>, <secret>]"
        assert rows["audit.sink_url"].default == "<secret>"
        assert rows["stack.service.healthcheck_token"].default == "<secret>"
        assert rows["public_creds.api_token"].default == '"unset-api-token"'
        assert rows["public_creds.role"].type_name == "Literal[reader, writer]"
        standalone = {row.field_name: row for row in _JourneyCredentials.describe_fields()}
        assert standalone["api_token"].default == '"unset-api-token"'

        rendered = _JourneyApp.describe(output_format="markdown", line_ending="\n")
        for secret in JOURNEY_LIVE_SECRETS:
            assert secret not in rendered

    def test_loading_keeps_values_live_and_masks_sensitive_mount_errors(
        self, journey: _JourneyDeployment
    ) -> None:
        app = journey.app

        # The deployment's values landed, including the shared variable the
        # public sibling reads.
        assert app.env_name == "prod"
        assert app.creds.api_token == "live-api-token-4c2f"
        assert app.creds.role == "writer"
        assert app.public_creds.api_token == "live-api-token-4c2f"
        assert app.stack.region == "eu-west-1"
        assert app.stack.service.healthcheck_token == "live-healthcheck-token-9b7"
        # The inactive audit section hydrated the shared singleton's value onto
        # an owned, masked copy.
        assert app.audit is not None
        assert app.audit.sink_url == "https://audit-shared.internal/sink"

        # One bad value on a shared variable fails both mounts: the sensitive
        # one redacted, the public one naming the value.
        with pytest.raises(MultipleValidationErrors) as exc_info:
            _JourneyApp.load_from_dict({**JOURNEY_DEPLOYMENT, "ANS_CREDS_ROLE": "escalate"})

        masked = [error for error in exc_info.value.errors if error.value == SENSITIVE_MASK]
        readable = [error for error in exc_info.value.errors if error.value == "escalate"]
        assert len(masked) == 1
        assert len(readable) == 1
        assert_secret_absent_from_chain(masked[0], "escalate")

    def test_load_field_agrees_with_the_mount_it_names(self) -> None:
        environ = {"ANS_CREDS_ROLE": "escalate", "ANS_CREDS_API_TOKEN": "live-api-token-4c2f"}

        token = _JourneyApp.load_field("creds.api_token", environ=environ, read_dotfiles=False)
        assert token == "live-api-token-4c2f"

        with pytest.raises(TypeCoercionError) as masked:
            _JourneyApp.load_field("creds.role", environ=environ, read_dotfiles=False)
        assert masked.value.value == SENSITIVE_MASK
        assert_secret_absent_from_chain(masked.value, "escalate")

        with pytest.raises(TypeCoercionError) as readable:
            _JourneyApp.load_field("public_creds.role", environ=environ, read_dotfiles=False)
        assert readable.value.value == "escalate"

    def test_repr_and_the_scrubber_agree_with_the_mounts(self, journey: _JourneyDeployment) -> None:
        app = journey.app

        # repr masks every sensitive mount and keeps the public sibling and the
        # plain root leaf readable. The shared token stays visible only through
        # the public sibling that legitimately reads it.
        assert "creds='**********'" in repr(app)
        assert "audit='**********'" in repr(app)
        assert "stack='**********'" in repr(app)
        assert "live-healthcheck-token-9b7" not in repr(app)
        assert "https://audit-shared.internal/sink" not in repr(app)
        assert repr(app.creds) == _MASKED_CREDS_REPR
        assert "live-api-token-4c2f" in repr(app.public_creds)

        # The scrubber yields exactly the sensitive mounts' secrets, deduped
        # across the two mounts that share them, and recursive=False stays
        # leaf-local to the root.
        yielded = list(app.iter_sensitive_values())
        assert set(yielded) == JOURNEY_LIVE_SECRETS | {"writer", "eu-west-1"}
        assert len(yielded) == len(set(yielded))
        assert list(app.iter_sensitive_values(recursive=False)) == []

        # The shared audit singleton itself was never marked or mutated.
        assert "https://audit-shared.internal/sink" in repr(_SHARED_AUDIT)
        assert list(_SHARED_AUDIT.iter_sensitive_values()) == []

    def test_extraction_and_grafting_keep_the_mount_secrecy(
        self, journey: _JourneyDeployment
    ) -> None:
        child = journey.app.creds

        assert repr(child) == _MASKED_CREDS_REPR
        assert set(child.iter_sensitive_values()) == {"live-api-token-4c2f", "writer"}

        class _GraftReceiver(DotEnvConfig):
            env_prefix = "ANS_GRAFT_"
            borrowed: _JourneyCredentials | None = Field(default=None)

        receiver = _GraftReceiver.load_from_dict({})
        receiver.borrowed = child

        assert "live-api-token-4c2f" not in repr(receiver)
        assert {"live-api-token-4c2f", "writer"} <= set(receiver.iter_sensitive_values())

        # A public copy derived by loading the section class directly stays
        # readable: sensitivity belongs to the mount, not to the class.
        standalone = _JourneyCredentials.load_from_dict(
            {"ANS_CREDS_API_TOKEN": "standalone-token-1a"}
        )
        assert "standalone-token-1a" in repr(standalone)

    def test_reload_masks_failures_rolls_back_and_keeps_the_mounts_sensitive(
        self, journey: _JourneyDeployment, tmp_path: Path
    ) -> None:
        app = journey.app
        before = dict(vars(app))
        before_creds = app.creds
        before_public_creds = app.public_creds
        before_stack = app.stack
        before_audit = app.audit

        # An operator's bad edit: the deployment's role line becomes invalid.
        # One bad value on a shared variable fails both mounts, redacted on the
        # sensitive one and readable on the public one.
        _write_deployment(tmp_path, ANS_CREDS_ROLE="escalate")
        with pytest.raises(MultipleValidationErrors) as exc_info:
            app.reload()
        assert len([error for error in exc_info.value.errors if error.value == SENSITIVE_MASK]) == 1
        assert len([error for error in exc_info.value.errors if error.value == "escalate"]) == 1
        assert vars(app) == before
        assert app.creds is before_creds
        assert app.creds.api_token == "live-api-token-4c2f"
        assert app.creds.role == "writer"
        assert app.public_creds is before_public_creds
        assert app.public_creds.role == "writer"
        assert app.stack is before_stack
        assert app.stack.region == "eu-west-1"
        assert app.stack.service.healthcheck_token == "live-healthcheck-token-9b7"
        assert app.audit is before_audit
        assert app.audit is not None
        assert app.audit.sink_url == "https://audit-shared.internal/sink"

        _write_deployment(tmp_path)
        assert app.reload() is app
        assert repr(app.creds) == _MASKED_CREDS_REPR
        assert set(app.iter_sensitive_values()) == JOURNEY_LIVE_SECRETS | {"writer", "eu-west-1"}

    def test_with_overrides_masks_errors_and_keeps_clones_sensitive(
        self, journey: _JourneyDeployment
    ) -> None:
        app = journey.app

        # One invalid override raises its specific error directly, redacted on
        # the sensitive mount, and leaves the source untouched.
        with pytest.raises(TypeCoercionError) as exc_info:
            app.with_overrides({"creds": {"role": "escalate"}})
        assert exc_info.value.value == SENSITIVE_MASK
        assert_secret_absent_from_chain(exc_info.value, "escalate")
        assert app.creds.api_token == "live-api-token-4c2f"

        derived = app.with_overrides({"creds": {"api_token": "override-token-5d"}})
        assert repr(derived.creds) == (
            "_JourneyCredentials(api_token='**********', role='**********')"
        )
        assert "override-token-5d" in set(derived.iter_sensitive_values())
        assert "override-token-5d" not in set(app.iter_sensitive_values())

        # A deactivated optional section drops out of the scrubber cleanly.
        deactivated = app.with_overrides({"audit": None})
        assert deactivated.audit is None
        assert "https://audit-shared.internal/sink" not in set(deactivated.iter_sensitive_values())
        assert "https://audit-shared.internal/sink" in set(app.iter_sensitive_values())
