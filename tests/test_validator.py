"""Tests for the Field(validator=...) custom validation/transformation hook."""

from collections.abc import Callable
from typing import Annotated, Any

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    MultipleValidationErrors,
    PostgresDsn,
    SecretStr,
    TypeCoercionError,
    ValidationError,
)
from dotenvmodel.fields import FieldInfo, ValidatorContext
from tests.conftest import assert_secret_absent_from_chain

CURATED_MESSAGE = "API key must start with 'sk-'"


def check_starts_sk(value: Any, ctx: ValidatorContext) -> Any:
    """Module-level check-only validator used by several tests."""
    if not str(value).startswith("sk-"):
        raise ValueError("API key must start with 'sk-'")
    return value


def _config_with_validator(
    field_type: Any, validator: Any, **field_kwargs: Any
) -> type[DotEnvConfig]:
    """Build a config class with one ``payload`` field run through ``validator``."""
    namespace: dict[str, Any] = {
        "__annotations__": {"payload": field_type},
        "payload": Field(validator=validator, **field_kwargs),
    }
    return type("Config", (DotEnvConfig,), namespace)


class _CustomValidationError(ValidationError):
    """A user-defined ``ValidationError`` subclass."""


class _CustomConstraintViolationError(ConstraintViolationError):
    """A user-defined ``ConstraintViolationError`` subclass."""


def _curated_constraint_hook() -> Callable[[Any, ValidatorContext], Any]:
    """An opted-in hook whose message is safe to show, with hook-owned metadata."""

    def curated_check(value: Any, ctx: ValidatorContext) -> Any:
        raise ConstraintViolationError(
            field_name="hook-field",
            value=None,
            constraint="custom-rule",
            error_msg=CURATED_MESSAGE,
            env_var_name="HOOK_ENV",
            safe_message=True,
        )

    return curated_check


def _curated_validation_hook() -> Callable[[Any, ValidatorContext], Any]:
    """An opted-in hook raising the base ``ValidationError`` class."""

    def curated_validation(value: Any, ctx: ValidatorContext) -> Any:
        raise ValidationError(
            field_name="hook-field",
            value=None,
            error_msg=CURATED_MESSAGE,
            env_var_name="HOOK_ENV",
            safe_message=True,
        )

    return curated_validation


def _custom_validation_error(ctx: ValidatorContext) -> Exception:
    return _CustomValidationError(
        field_name=ctx.field_name,
        value=None,
        error_msg="leaked hunter2-secret",
        env_var_name=ctx.env_var_name,
        safe_message=True,
    )


def _custom_constraint_error(ctx: ValidatorContext) -> Exception:
    return _CustomConstraintViolationError(
        field_name=ctx.field_name,
        value=None,
        constraint="custom-rule",
        error_msg="leaked hunter2-secret",
        env_var_name=ctx.env_var_name,
        safe_message=True,
    )


class TestValidatorTransform:
    """Test that validator return values replace the field value."""

    def test_transform_lowercase(self) -> None:
        """The hook's return value becomes the final value."""

        class Config(DotEnvConfig):
            region: str = Field(default="US-EAST-1", validator=lambda v, ctx: v.lower())

        config = Config.load_from_dict({})
        assert config.region == "us-east-1"

    def test_transform_applied_to_env_value(self) -> None:
        """Transforms apply to coerced env values too."""

        class Config(DotEnvConfig):
            region: str = Field(validator=lambda v, ctx: v.strip().upper())

        config = Config.load_from_dict({"REGION": "eu-west-1"})
        assert config.region == "EU-WEST-1"

    def test_transform_receives_coerced_value(self) -> None:
        """The hook receives the coerced value, not the raw string."""
        received: list[Any] = []

        def spy(value: Any, ctx: ValidatorContext) -> Any:
            received.append(value)
            return value

        class Config(DotEnvConfig):
            port: int = Field(validator=spy)

        config = Config.load_from_dict({"PORT": "8000"})
        assert config.port == 8000
        assert received == [8000]
        assert isinstance(received[0], int)


class TestValidatorContext:
    """Test the ValidatorContext contents passed to the hook."""

    def test_context_contents(self) -> None:
        """Context carries the field name and resolved env var name."""
        contexts: list[ValidatorContext] = []

        def spy(value: Any, ctx: ValidatorContext) -> Any:
            contexts.append(ctx)
            return value

        class Config(DotEnvConfig):
            api_key: str = Field(validator=spy)

        config = Config.load_from_dict({"API_KEY": "sk-abc"})
        assert config.api_key == "sk-abc"
        assert len(contexts) == 1
        assert contexts[0].field_name == "api_key"
        assert contexts[0].env_var_name == "API_KEY"

    def test_context_with_prefix_and_alias(self) -> None:
        """env_var_name reflects env_prefix and alias resolution."""
        contexts: list[ValidatorContext] = []

        def spy(value: Any, ctx: ValidatorContext) -> Any:
            contexts.append(ctx)
            return value

        class Config(DotEnvConfig):
            env_prefix = "APP_"

            name: str = Field(validator=spy)
            token: str = Field(alias="SECRET_TOKEN", validator=spy)

        Config.load_from_dict({"APP_NAME": "x", "SECRET_TOKEN": "y"})
        assert contexts[0].env_var_name == "APP_NAME"
        assert contexts[1].env_var_name == "SECRET_TOKEN"

    def test_context_is_frozen(self) -> None:
        """ValidatorContext is immutable."""
        ctx = ValidatorContext(field_name="a", env_var_name="A")
        with pytest.raises(AttributeError):
            # Frozen dataclass: static assignment is rejected by the checkers;
            # the runtime immutability probe is intentionally dynamic.
            setattr(ctx, "field_name", "b")  # noqa: B010


class TestValidatorErrorWrapping:
    """Test ValueError/TypeError from hooks become ConstraintViolationError."""

    def test_value_error_wrapped(self) -> None:
        """A hook ValueError is wrapped with constraint=validator=<fn name>."""

        class Config(DotEnvConfig):
            api_key: str = Field(validator=check_starts_sk)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"API_KEY": "pk-abc"})

        assert exc_info.value.constraint == "validator=check_starts_sk"
        assert "API key must start with 'sk-'" in exc_info.value.error_msg
        assert exc_info.value.field_name == "api_key"
        assert exc_info.value.env_var_name == "API_KEY"

    def test_type_error_wrapped(self) -> None:
        """A hook TypeError is also wrapped."""

        def bad(value: Any, ctx: ValidatorContext) -> Any:
            raise TypeError("expected something else")

        class Config(DotEnvConfig):
            value: str = Field(validator=bad)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"VALUE": "x"})

        assert exc_info.value.constraint == "validator=bad"
        assert "expected something else" in exc_info.value.error_msg

    def test_lambda_uses_lambda_name(self) -> None:
        """Lambdas report '<lambda>' as the validator name."""

        def raise_err(v: Any, ctx: ValidatorContext) -> Any:
            raise ValueError("nope")

        class Config(DotEnvConfig):
            value: str = Field(validator=lambda v, ctx: raise_err(v, ctx))

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"VALUE": "x"})

        assert exc_info.value.constraint == "validator=<lambda>"

    def test_aggregation_into_multiple_validation_errors(self) -> None:
        """Validator failures aggregate like any other constraint failure."""

        def no_a(value: Any, ctx: ValidatorContext) -> Any:
            if "a" in value:
                raise ValueError("no 'a' allowed")
            return value

        class Config(DotEnvConfig):
            first: str = Field(validator=no_a)
            second: str = Field(validator=no_a)

        with pytest.raises(MultipleValidationErrors) as exc_info:
            Config.load_from_dict({"FIRST": "aaa", "SECOND": "bab"})

        assert len(exc_info.value.errors) == 2
        assert all(isinstance(e, ConstraintViolationError) for e in exc_info.value.errors)
        assert {e.field_name for e in exc_info.value.errors} == {"first", "second"}
        for e in exc_info.value.errors:
            assert isinstance(e, ConstraintViolationError)
            assert e.constraint == "validator=no_a"

    def test_constraint_violation_error_passes_through(self) -> None:
        """A hook raising ConstraintViolationError directly is not re-wrapped."""

        def custom(value: Any, ctx: ValidatorContext) -> Any:
            raise ConstraintViolationError(
                field_name=ctx.field_name,
                value=value,
                constraint="custom-rule",
                error_msg="My custom message",
                env_var_name=ctx.env_var_name,
            )

        class Config(DotEnvConfig):
            value: str = Field(validator=custom)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"VALUE": "x"})

        assert exc_info.value.constraint == "custom-rule"
        assert exc_info.value.error_msg == "My custom message"

    def test_other_exceptions_bubble_up(self) -> None:
        """Non-validation exceptions (programming errors) are not wrapped."""

        def broken(value: Any, ctx: ValidatorContext) -> Any:
            raise RuntimeError("bug in the hook")

        class Config(DotEnvConfig):
            value: str = Field(validator=broken)

        with pytest.raises(RuntimeError, match="bug in the hook"):
            Config.load_from_dict({"VALUE": "x"})


class TestValidatorPipelineSemantics:
    """Test where the hook sits in the load pipeline."""

    def test_runs_after_builtin_constraints(self) -> None:
        """Built-in constraints run first; a failing built-in means no hook call."""
        calls: list[Any] = []

        def spy(value: Any, ctx: ValidatorContext) -> Any:
            calls.append(value)
            return value

        class Config(DotEnvConfig):
            key: str = Field(min_length=5, validator=spy)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"KEY": "abc"})

        assert exc_info.value.constraint == "min_length=5"
        assert calls == []

    def test_builtins_not_rerun_after_transform(self) -> None:
        """A transform result is not re-checked against built-in constraints."""

        class Config(DotEnvConfig):
            key: str = Field(min_length=5, validator=lambda v, ctx: v[:2])

        # "abcdef" passes min_length=5, then the hook shortens to "ab" —
        # min_length is NOT re-run on the transformed value.
        config = Config.load_from_dict({"KEY": "abcdef"})
        assert config.key == "ab"

    def test_skipped_on_none(self) -> None:
        """The hook never runs for None values."""
        calls: list[Any] = []

        def spy(value: Any, ctx: ValidatorContext) -> Any:
            calls.append(value)
            return value

        class Config(DotEnvConfig):
            value: str | None = Field(default=None, validator=spy)

        config = Config.load_from_dict({})
        assert config.value is None
        assert calls == []

    def test_skipped_on_empty_optional(self) -> None:
        """Empty env values for Optional fields coerce to None — hook skipped."""
        calls: list[Any] = []

        def spy(value: Any, ctx: ValidatorContext) -> Any:
            calls.append(value)
            return value

        class Config(DotEnvConfig):
            value: str | None = Field(default=None, validator=spy)

        config = Config.load_from_dict({"VALUE": ""})
        assert config.value is None
        assert calls == []

    def test_runs_with_validate_false(self) -> None:
        """The hook is part of loading: it runs even with validate=False."""

        class Config(DotEnvConfig):
            region: str = Field(validator=lambda v, ctx: v.lower())

        config = Config.load_from_dict({"REGION": "US-EAST-1"}, validate=False)
        assert config.region == "us-east-1"

    def test_failing_validator_raises_with_validate_false(self) -> None:
        """A failing validator still raises through validate=False.

        The validator is part of loading, not validation: a ValueError from
        the hook is wrapped in ConstraintViolationError even when the built-in
        validation pass is skipped.
        """

        def fail(value: Any, ctx: ValidatorContext) -> Any:
            raise ValueError("always fails")

        class Config(DotEnvConfig):
            value: str = Field(validator=fail)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"VALUE": "x"}, validate=False)

        assert "always fails" in exc_info.value.error_msg

    def test_runs_on_default_value(self) -> None:
        """The hook applies to defaults, not just env-provided values."""

        class Config(DotEnvConfig):
            region: str = Field(default="US-EAST-1", validator=lambda v, ctx: v.lower())

        config = Config.load_from_dict({})
        assert config.region == "us-east-1"

    def test_runs_on_coerced_default_value(self) -> None:
        """The hook receives the coerced default for non-str field types.

        A str default for a non-str field is routed through coerce_value before
        the hook runs (GROUP A fix), so the hook sees the typed value, not the
        raw string.
        """
        received: list[Any] = []

        def spy(value: Any, ctx: ValidatorContext) -> Any:
            received.append(value)
            return value

        class Config(DotEnvConfig):
            port: int = Field(default="8000", validator=spy)

        config = Config.load_from_dict({})
        assert config.port == 8000
        assert received == [8000]
        assert isinstance(received[0], int)


class TestValidatorSecretStr:
    """Test SecretStr handling: masked reporting and no plaintext leaks."""

    def test_secret_pass(self) -> None:
        """A passing SecretStr value flows through the hook."""

        def check(value: Any, ctx: ValidatorContext) -> Any:
            if not value.get_secret_value().startswith("sk-"):
                raise ValueError("bad prefix")
            return value

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(validator=check)

        config = Config.load_from_dict({"API_KEY": "sk-secret"})
        assert config.api_key.get_secret_value() == "sk-secret"

    def test_secret_error_reports_masked_value(self) -> None:
        """The wrapped error carries the masked SecretStr, not plaintext."""

        def leaky_check(value: Any, ctx: ValidatorContext) -> Any:
            # A badly-behaved hook that embeds the plaintext in its message
            raise ValueError(f"invalid key: {value.get_secret_value()}")

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(validator=leaky_check)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"API_KEY": "pk-super-secret"})

        err = exc_info.value
        assert err.constraint == "validator=leaky_check"
        msg = str(err)
        assert "pk-super-secret" not in msg
        assert "**********" in msg
        # The hook's exception text must NOT be embedded for secrets
        assert "invalid key" not in msg

    def test_secret_no_plaintext_anywhere_in_chain(self) -> None:
        """No plaintext in the exception or anywhere in __cause__/__context__."""

        def leaky_check(value: Any, ctx: ValidatorContext) -> Any:
            raise ValueError(f"invalid key: {value.get_secret_value()}")

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(validator=leaky_check)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"API_KEY": "pk-super-secret"})

        exc: BaseException | None = exc_info.value
        while exc is not None:
            assert "pk-super-secret" not in str(exc)
            assert "pk-super-secret" not in str(getattr(exc, "value", ""))
            exc = exc.__cause__ or exc.__context__

    def test_non_secret_includes_hook_message_and_cause(self) -> None:
        """Non-secret fields embed str(e) and chain to the original error."""

        def check(value: Any, ctx: ValidatorContext) -> Any:
            raise ValueError("must be fancy")

        class Config(DotEnvConfig):
            value: str = Field(validator=check)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"VALUE": "plain"})

        err = exc_info.value
        assert "must be fancy" in err.error_msg
        assert isinstance(err.__cause__, ValueError)


class TestValidatorFieldInfo:
    """Test FieldInfo handling of the validator parameter."""

    def test_validator_stored_on_field_info(self) -> None:
        """FieldInfo stores the validator callable."""

        def hook(value: Any, ctx: ValidatorContext) -> Any:
            return value

        info = FieldInfo(validator=hook)
        assert info.validator is hook
        assert FieldInfo().validator is None

    def test_non_callable_validator_rejected(self) -> None:
        """Field(validator=...) must be callable or raise TypeError at construction."""
        with pytest.raises(TypeError) as exc_info:
            Field(validator="not-a-callable")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert "validator" in str(exc_info.value)
        assert "callable" in str(exc_info.value).lower()


class TestValidatorSensitiveHardening:
    """GROUP B: masking on declared type, no-chain errors, and result re-wrapping."""

    def test_secretstr_str_result_re_wrapped(self) -> None:
        """A hook returning a plain str for a SecretStr field is re-wrapped."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(validator=lambda v, ctx: v.get_secret_value().upper())

        config = Config.load_from_dict({"API_KEY": "sk-abc"})
        assert isinstance(config.api_key, SecretStr)
        assert config.api_key.get_secret_value() == "SK-ABC"
        assert repr(config.api_key) == "SecretStr('**********')"

    def test_dsn_str_result_re_wrapped(self) -> None:
        """A hook returning a plain str for a DSN field is re-constructed."""

        class Config(DotEnvConfig):
            db: PostgresDsn = Field(validator=lambda v, ctx: str(v).replace("host", "host2"))

        config = Config.load_from_dict({"DB": "postgresql://user:hunter2@host/db"})
        assert isinstance(config.db, PostgresDsn)
        assert config.db.host == "host2"
        assert "hunter2" not in repr(config.db)

    def test_dsn_str_result_invalid_masked(self) -> None:
        """A hook returning an invalid str for a DSN field is masked, not leaked."""

        class Config(DotEnvConfig):
            db: PostgresDsn = Field(validator=lambda v, ctx: "not-a-valid-dsn")

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"DB": "postgresql://user:hunter2@host/db"})

        err = exc_info.value
        assert "hunter2" not in str(err)
        assert "hunter2" not in repr(err)
        assert "not-a-valid-dsn" not in str(err)

    def test_secretstr_runtime_error_masked_no_chain(self) -> None:
        """A RuntimeError on a SecretStr field is masked and leaves no chain."""

        def boom(value: Any, ctx: ValidatorContext) -> Any:
            raise RuntimeError(f"bad secret: {value.get_secret_value()}")

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(validator=boom)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"API_KEY": "super-secret"})

        err = exc_info.value
        assert err.constraint == "validator=boom"
        assert "super-secret" not in str(err)
        assert "super-secret" not in repr(err)
        assert "bad secret" not in str(err)
        assert "bad secret" not in repr(err)
        assert err.__cause__ is None
        assert err.__context__ is None
        # Exhaustive walk: nothing in the chain carries the secret/text
        assert_secret_absent_from_chain(err, "super-secret", "bad secret")

    def test_dsn_hook_error_password_absent_everywhere(self) -> None:
        """A RuntimeError on a DSN field never leaks the URL password."""

        def boom(value: Any, ctx: ValidatorContext) -> Any:
            raise RuntimeError(f"invalid dsn: {value}")

        class Config(DotEnvConfig):
            db: PostgresDsn = Field(validator=boom)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"DB": "postgresql://user:hunter2@host/db"})

        err = exc_info.value
        assert "hunter2" not in str(err)
        assert "hunter2" not in repr(err)
        assert "invalid dsn" not in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None

    def test_dsn_hook_value_error_password_absent(self) -> None:
        """A ValueError on a DSN field masks the URL password everywhere."""

        def boom(value: Any, ctx: ValidatorContext) -> Any:
            raise ValueError(f"cannot use {value}")

        class Config(DotEnvConfig):
            db: PostgresDsn = Field(validator=boom)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"DB": "postgresql://user:hunter2@host/db"})

        err = exc_info.value
        assert "hunter2" not in str(err)
        assert "hunter2" not in repr(err)
        assert "cannot use" not in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None

    def test_secretstr_hook_cve_masked_reconstructed(self) -> None:
        """A hook-raised CVE on a SecretStr field is re-constructed masked."""

        def custom(value: Any, ctx: ValidatorContext) -> Any:
            raise ConstraintViolationError(
                field_name=ctx.field_name,
                value=value,
                constraint="custom-rule",
                error_msg=f"bad: {value.get_secret_value()}",
                env_var_name=ctx.env_var_name,
            )

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(validator=custom)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"API_KEY": "super-secret"})

        err = exc_info.value
        # constraint, value, and message are all replaced/masked
        assert err.constraint == "validator=custom"
        assert "super-secret" not in str(err)
        assert "bad:" not in str(err)
        assert "**********" in str(err)
        assert "validator=custom" in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None

    def test_secretstr_hook_cve_constraint_secret_masked(self) -> None:
        """A hook CVE with the secret embedded in ``constraint=`` is masked.

        Regression test: the masked reconstruction must not preserve a
        hook-authored constraint string, since it may embed the plaintext.
        """

        def custom(value: Any, ctx: ValidatorContext) -> Any:
            raise ConstraintViolationError(
                field_name=ctx.field_name,
                value=value,
                constraint=f"must_not_equal={value.get_secret_value()}",
                error_msg="rejected",
                env_var_name=ctx.env_var_name,
            )

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(validator=custom)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"API_KEY": "super-secret"})

        err = exc_info.value
        assert err.constraint == "validator=custom"
        assert "super-secret" not in str(err)
        assert "super-secret" not in repr(err)
        assert "must_not_equal" not in str(err)
        assert "must_not_equal" not in repr(err)
        assert err.__cause__ is None
        assert err.__context__ is None

    def test_masking_follows_declared_type_not_instance(self) -> None:
        """Masking follows the declared type even when the value isn't a SecretStr.

        A non-str default on a SecretStr field is left untouched by coercion, so
        the runtime value is an int — but the field is still declared SecretStr,
        so a hook failure is masked generically.
        """

        def boom(value: Any, ctx: ValidatorContext) -> Any:
            raise RuntimeError(f"got {value}")

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(default=42, validator=boom)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        err = exc_info.value
        assert "**********" in str(err)
        assert "got" not in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None


class TestSensitiveValidatorCuratedMessage:
    """An explicit ``safe_message`` opt-in surfaces a value-free diagnostic."""

    @pytest.mark.parametrize(
        ("field_type", "external_data", "field_kwargs"),
        [
            pytest.param(SecretStr, {"PAYLOAD": "hunter2-secret"}, {}, id="secretstr"),
            pytest.param(
                PostgresDsn,
                {"PAYLOAD": "postgresql://user:hunter2-secret@host/db"},
                {},
                id="dsn",
            ),
            pytest.param(
                str, {"PAYLOAD": "hunter2-secret"}, {"sensitive": True}, id="sensitive-plain"
            ),
            pytest.param(
                list[SecretStr],
                {"PAYLOAD": "hunter2-a,hunter2-b"},
                {},
                id="secret-collection",
            ),
        ],
    )
    def test_curated_message_is_surfaced(
        self,
        field_type: Any,
        external_data: dict[str, str],
        field_kwargs: dict[str, Any],
    ) -> None:
        config_cls = _config_with_validator(field_type, _curated_constraint_hook(), **field_kwargs)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict(external_data)

        err = exc_info.value
        assert err.error_msg == CURATED_MESSAGE
        assert err.constraint == "validator=curated_check"
        # The call site owns the identity, not the hook's own metadata.
        assert err.field_name == "payload"
        assert err.env_var_name == "PAYLOAD"
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2", "custom-rule", "hook-field", "HOOK_ENV")

    def test_curated_message_drops_preexisting_exception_context(self) -> None:
        """Caller error handling must not attach its exception to the curated failure."""
        config_cls = _config_with_validator(SecretStr, _curated_constraint_hook())

        try:
            raise ValueError("hunter2-secret")
        except ValueError:
            with pytest.raises(ConstraintViolationError) as exc_info:
                config_cls.load_from_dict({"PAYLOAD": "hunter2-secret"})

        err = exc_info.value
        assert err.error_msg == CURATED_MESSAGE
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2-secret")

    def test_base_validation_error_opt_in_is_honoured(self) -> None:
        """The base ``ValidationError`` qualifies, not only ``ConstraintViolationError``."""
        config_cls = _config_with_validator(SecretStr, _curated_validation_hook())

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"PAYLOAD": "hunter2-secret"})

        err = exc_info.value
        assert err.error_msg == CURATED_MESSAGE
        assert err.constraint == "validator=curated_validation"
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2", "hook-field", "HOOK_ENV")

    def test_reconstruction_drops_hook_owned_attributes(self) -> None:
        """Only the curated message survives; the original error object does not."""
        hook_error = ConstraintViolationError(
            field_name="hook-field",
            value=None,
            constraint="custom-rule",
            error_msg=CURATED_MESSAGE,
            safe_message=True,
        )
        # Dynamic attribute simulates metadata attached by an application hook.
        setattr(hook_error, "internal_detail", "hunter2-secret")  # noqa: B010

        def hook(value: Any, ctx: ValidatorContext) -> Any:
            raise hook_error

        config_cls = _config_with_validator(SecretStr, hook)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"PAYLOAD": "hunter2-secret"})

        err = exc_info.value
        assert err is not hook_error
        assert not hasattr(err, "internal_detail")
        assert err.error_msg == CURATED_MESSAGE
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2-secret", "internal_detail")

    def test_hook_constraint_is_replaced_even_when_opted_in(self) -> None:
        """The opt-in carries only ``error_msg``; a hook constraint is never copied."""

        def hook(value: Any, ctx: ValidatorContext) -> Any:
            raise ConstraintViolationError(
                field_name=ctx.field_name,
                value=None,
                constraint=f"must_not_equal={value.get_secret_value()}",
                error_msg=CURATED_MESSAGE,
                env_var_name=ctx.env_var_name,
                safe_message=True,
            )

        config_cls = _config_with_validator(SecretStr, hook)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"PAYLOAD": "hunter2-secret"})

        err = exc_info.value
        assert err.error_msg == CURATED_MESSAGE
        assert err.constraint == "validator=hook"
        assert "must_not_equal" not in str(err)
        assert_secret_absent_from_chain(err, "hunter2-secret")


class TestSensitiveValidatorMaskedFallback:
    """Every failure short of the full opt-in contract stays generically masked."""

    @pytest.mark.parametrize(
        "exception_factory",
        [
            pytest.param(
                lambda ctx: ValidationError(
                    field_name=ctx.field_name,
                    value=None,
                    error_msg="leaked hunter2-secret",
                    env_var_name=ctx.env_var_name,
                ),
                id="unmarked-validation-error",
            ),
            pytest.param(
                lambda ctx: ConstraintViolationError(
                    field_name=ctx.field_name,
                    value=None,
                    constraint="custom-rule",
                    error_msg="leaked hunter2-secret",
                    env_var_name=ctx.env_var_name,
                ),
                id="unmarked-constraint-violation",
            ),
            pytest.param(
                lambda ctx: ValidationError(
                    field_name=ctx.field_name,
                    value="hunter2-secret",
                    error_msg="leaked hunter2-secret",
                    env_var_name=ctx.env_var_name,
                    safe_message=True,
                ),
                id="validation-error-with-value",
            ),
            pytest.param(
                lambda ctx: ConstraintViolationError(
                    field_name=ctx.field_name,
                    value="hunter2-secret",
                    constraint="custom-rule",
                    error_msg="leaked hunter2-secret",
                    env_var_name=ctx.env_var_name,
                    safe_message=True,
                ),
                id="constraint-violation-with-value",
            ),
            pytest.param(
                lambda ctx: ValidationError(
                    field_name=ctx.field_name,
                    value=None,
                    error_msg="   ",
                    env_var_name=ctx.env_var_name,
                    safe_message=True,
                ),
                id="whitespace-message",
            ),
            pytest.param(
                lambda ctx: ValidationError(
                    field_name=ctx.field_name,
                    value=None,
                    error_msg="",
                    env_var_name=ctx.env_var_name,
                    safe_message=True,
                ),
                id="empty-message",
            ),
            pytest.param(
                lambda ctx: ValidationError(
                    field_name=ctx.field_name,
                    value=None,
                    error_msg=None,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Deliberately invalid: exercises the runtime guard.
                    env_var_name=ctx.env_var_name,
                    safe_message=True,
                ),
                id="non-string-message",
            ),
            pytest.param(_custom_validation_error, id="validation-error-subclass"),
            pytest.param(_custom_constraint_error, id="constraint-violation-subclass"),
            pytest.param(
                lambda ctx: ValueError("leaked hunter2-secret and hook prose"),
                id="value-error",
            ),
            pytest.param(
                lambda ctx: TypeError("leaked hunter2-secret and hook prose"),
                id="type-error",
            ),
        ],
    )
    def test_non_qualifying_failure_is_masked(
        self, exception_factory: Callable[[ValidatorContext], Exception]
    ) -> None:
        def rejecting_hook(value: Any, ctx: ValidatorContext) -> Any:
            raise exception_factory(ctx)

        config_cls = _config_with_validator(SecretStr, rejecting_hook)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({"PAYLOAD": "hunter2-secret"})

        err = exc_info.value
        assert err.error_msg == "validator=rejecting_hook rejected the value"
        assert err.constraint == "validator=rejecting_hook"
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(
            err, "hunter2-secret", "leaked", "hook prose", "custom-rule"
        )


class TestValidatorSensitiveCollections:
    """Inline hooks on collection fields holding secrets never leak the value.

    ``list[SecretStr]`` and friends are sensitive by declaration, so the hook's
    failure is masked generically even though the field has no
    ``sensitive=True`` flag and the value may still hold bare ``str`` items.
    """

    @pytest.mark.parametrize(
        ("field_type", "default"),
        [
            pytest.param(list[SecretStr], ["hunter2-secret"], id="list"),
            pytest.param(dict[str, SecretStr], {"api": "hunter2-secret"}, id="dict-value"),
            pytest.param(dict[SecretStr, str], {"hunter2-secret": "v"}, id="dict-key"),
            pytest.param(set[SecretStr], {"hunter2-secret"}, id="set"),
            pytest.param(tuple[SecretStr, ...], ("hunter2-secret",), id="tuple"),
            pytest.param(frozenset[SecretStr], frozenset({"hunter2"}), id="frozenset"),
            pytest.param(
                list[PostgresDsn],
                ["postgresql://user:hunter2-secret@host/db"],
                id="list-dsn",
            ),
            pytest.param(list[SecretStr] | None, ["hunter2-secret"], id="optional-list"),
            pytest.param(list[list[SecretStr]], [["hunter2-secret"]], id="nested-list"),
            pytest.param(Annotated[list[SecretStr], "meta"], ["hunter2-secret"], id="annotated"),
        ],
    )
    def test_hook_failure_is_masked_generically(self, field_type: Any, default: Any) -> None:
        def leaky(value: Any, ctx: ValidatorContext) -> Any:
            raise ValueError(f"leaked {value} and hook prose")

        config_cls = _config_with_validator(field_type, leaky, default=default)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config_cls.load_from_dict({})

        err = exc_info.value
        assert err.constraint == "validator=leaky"
        assert err.error_msg == "validator=leaky rejected the value"
        assert err.value == "**********"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2", "hook prose")


class TestValidatorNoneReturn:
    """GROUP B5: a hook returning None is only valid for Optional fields."""

    def test_none_return_required_field_raises(self) -> None:
        """A hook returning None for a non-optional field raises TypeCoercionError."""

        class Config(DotEnvConfig):
            value: str = Field(validator=lambda v, ctx: None)

        with pytest.raises(TypeCoercionError, match="non-optional"):
            Config.load_from_dict({"VALUE": "x"})

    def test_none_return_required_field_reports_declared_type(self) -> None:
        """The TypeCoercionError message names the declared type, not 'unknown'.

        The plain (non-sensitive) path must thread the Optional-unwrapped
        declared type into the error so the hint reads ``valid str`` rather
        than the useless ``valid unknown``.
        """

        class Config(DotEnvConfig):
            value: str = Field(validator=lambda v, ctx: None)

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"VALUE": "x"})

        msg = str(exc_info.value)
        assert "str" in msg
        assert "unknown" not in msg

    def test_none_return_optional_field_allowed(self) -> None:
        """A hook returning None for an Optional field loads None."""

        class Config(DotEnvConfig):
            value: str | None = Field(default="x", validator=lambda v, ctx: None)

        config = Config.load_from_dict({})
        assert config.value is None

    def test_none_return_optional_secretstr_allowed(self) -> None:
        """A hook returning None for an Optional SecretStr field loads None."""

        class Config(DotEnvConfig):
            api_key: SecretStr | None = Field(validator=lambda v, ctx: None)

        config = Config.load_from_dict({"API_KEY": "sk-abc"})
        assert config.api_key is None

    def test_none_return_required_secretstr_raises(self) -> None:
        """A hook returning None for a non-optional SecretStr field raises."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(validator=lambda v, ctx: None)

        with pytest.raises(TypeCoercionError, match="non-optional"):
            Config.load_from_dict({"API_KEY": "sk-abc"})


class TestValidatorNameRendering:
    """GROUP B8: validator name rendering is DRY and consistent."""

    def test_partial_validator_name_in_repr_and_error(self) -> None:
        """A functools.partial validator renders its name consistently."""
        from functools import partial

        def base_check(value: Any, ctx: ValidatorContext) -> Any:
            raise ValueError("nope")

        partial_check = partial(base_check)

        # FieldInfo repr
        info = FieldInfo(validator=partial_check)  # type: ignore[arg-type]
        assert "validator=partial" in repr(info)

        # Error path
        class Config(DotEnvConfig):
            value: str = Field(validator=partial_check)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"VALUE": "x"})

        assert exc_info.value.constraint == "validator=partial"

    def test_lambda_name_in_repr(self) -> None:
        """A lambda validator renders '<lambda>' in FieldInfo repr."""

        info = FieldInfo(validator=lambda v, ctx: v)  # type: ignore[arg-type]
        assert "validator=<lambda>" in repr(info)


class TestValidatorEmptyMessage:
    """GROUP B7: an empty hook error message uses a fallback."""

    def test_empty_hook_message_uses_fallback(self) -> None:
        """An empty hook error message avoids a bare 'Error:' line."""

        def empty(value: Any, ctx: ValidatorContext) -> Any:
            raise ValueError("")

        class Config(DotEnvConfig):
            value: str = Field(validator=empty)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"VALUE": "x"})

        assert "validator failed" in str(exc_info.value)


class TestValidatorCheapPins:
    """One-assertion pins for validator edge behaviors."""

    def test_transform_on_bool_field(self) -> None:
        """A validator can transform a bool field's coerced value."""

        class Config(DotEnvConfig):
            flag: bool = Field(default=False, validator=lambda v, ctx: not v)

        config = Config.load_from_dict({"FLAG": "true"})
        assert config.flag is False

    def test_transform_on_list_field(self) -> None:
        """A validator can transform a list field's items (e.g. uppercase them)."""

        class Config(DotEnvConfig):
            tags: list[str] = Field(
                default_factory=list, validator=lambda v, ctx: [t.upper() for t in v]
            )

        config = Config.load_from_dict({"TAGS": "a,b,c"})
        assert config.tags == ["A", "B", "C"]

    def test_one_arg_validator_typeerror_wrapped(self) -> None:
        """A 1-arg callable (no ctx) gets a TypeError that's wrapped as CVE.

        The hook signature is ``Callable[[Any, ValidatorContext], Any]``; a
        wrong-arity callable raises ``TypeError`` when called with two args,
        which is wrapped in ``ConstraintViolationError`` so callers get a clear
        validation error rather than a confusing ``TypeError``.
        """

        def one_arg(value: str) -> str:
            return value

        class Config(DotEnvConfig):
            value: str = Field(validator=one_arg)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({"VALUE": "x"})

        assert exc_info.value.constraint == "validator=one_arg"
