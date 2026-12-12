"""Regression tests: str defaults are coerced for non-str field types.

Previously the missing-value branch of ``DotEnvConfig._process_field`` used
``field_info.get_default()`` verbatim, so a ``str`` default for a non-``str``
field bypassed coercion and validation: a ``SecretStr`` field with
``default='sekret'`` loaded a plaintext ``str`` (repr leaked it, pickle block
bypassed, ``get_secret_value`` raised), an ``int`` str default skipped ``le``,
a ``bool`` str default stayed truthy, and DSN/UUID/Decimal/Path/Json/list str
defaults were type-confused.

These tests pin the corrected behavior: a ``str`` default whose
Optional-unwrapped field type is not ``str`` is routed through
``coerce_value`` so it flows through the same typing/validation as env values.
A ``str`` default for a ``str``-ish type (``str``/``Optional[str]``) is NOT
re-coerced (the unwrap gate), preserving the Optional empty-string -> ``None``
semantics.
"""

import pickle
import traceback
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    Json,
    PostgresDsn,
    SecretStr,
    TypeCoercionError,
)


class TestDefaultCoercionSecretStr:
    """SecretStr str-defaults must be wrapped, masked, and pickle-protected."""

    def test_str_default_wrapped_to_secretstr(self) -> None:
        """A str default for a SecretStr field becomes a real SecretStr."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(default="sekret")

        config = Config.load_from_dict({})
        assert isinstance(config.api_key, SecretStr)
        assert config.api_key.get_secret_value() == "sekret"
        assert repr(config.api_key) == "SecretStr('**********')"

    def test_str_default_pickle_blocked(self) -> None:
        """A SecretStr str-default keeps the pickle guard."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(default="sekret")

        config = Config.load_from_dict({})
        with pytest.raises(TypeError):
            pickle.dumps(config.api_key)

    def test_str_default_constraint_failure_masked(self) -> None:
        """A constraint failure on a SecretStr str-default masks the plaintext."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(default="leaked-secret-value", min_length=32)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})

        msg = str(exc_info.value)
        assert "leaked-secret-value" not in msg
        assert "**********" in msg
        assert exc_info.value.constraint == "min_length=32"
        # No plaintext anywhere in the exception chain
        exc: BaseException | None = exc_info.value
        while exc is not None:
            assert "leaked-secret-value" not in str(exc)
            assert "leaked-secret-value" not in str(getattr(exc, "value", ""))
            exc = exc.__cause__ or exc.__context__


class TestDefaultCoercionDsn:
    """DSN str-defaults must be validated, redacted, and parseable."""

    def test_dsn_str_default_validated_and_usable(self) -> None:
        """A str default for a PostgresDsn field is constructed and parseable."""

        class Config(DotEnvConfig):
            db: PostgresDsn = Field(default="postgresql://user:hunter2@host:5432/db")

        config = Config.load_from_dict({})
        assert isinstance(config.db, PostgresDsn)
        assert config.db.host == "host"
        assert config.db.database == "db"
        # functional access to the password still works
        assert config.db.password == "hunter2"

    def test_dsn_str_default_repr_redacted(self) -> None:
        """The repr of a DSN str-default masks the password."""

        class Config(DotEnvConfig):
            db: PostgresDsn = Field(default="postgresql://user:hunter2@host:5432/db")

        config = Config.load_from_dict({})
        assert "hunter2" not in repr(config.db)
        assert "hunter2" not in repr(config)

    def test_dsn_str_default_bad_scheme_raises(self) -> None:
        """An invalid DSN str-default is rejected at coercion time."""

        class Config(DotEnvConfig):
            db: PostgresDsn = Field(default="ftp://host/db")

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({})


class TestDefaultCoercionScalars:
    """int/bool/UUID/Json/list/Path str-defaults are coerced to their types."""

    def test_int_str_default_le_enforced(self) -> None:
        """An int str-default is coerced and then constraint-checked."""

        class Config(DotEnvConfig):
            port: int = Field(default="99999", le=65535)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_from_dict({})
        assert exc_info.value.constraint == "le=65535"

    def test_int_str_default_valid_coerced(self) -> None:
        """A valid int str-default becomes a real int."""

        class Config(DotEnvConfig):
            port: int = Field(default="8080", le=65535)

        config = Config.load_from_dict({})
        assert config.port == 8080
        assert isinstance(config.port, int)

    def test_bool_str_default_false_coerced(self) -> None:
        """A 'false' str default for a bool field becomes False, not truthy."""

        class Config(DotEnvConfig):
            debug: bool = Field(default="false")

        config = Config.load_from_dict({})
        assert config.debug is False

    def test_bool_str_default_true_coerced(self) -> None:
        """A 'true' str default for a bool field becomes True."""

        class Config(DotEnvConfig):
            debug: bool = Field(default="true")

        config = Config.load_from_dict({})
        assert config.debug is True

    def test_uuid_str_default_coerced(self) -> None:
        """A UUID str default becomes a UUID instance."""

        class Config(DotEnvConfig):
            tenant: UUID = Field(default="12345678-1234-5678-1234-567812345678")

        config = Config.load_from_dict({})
        assert isinstance(config.tenant, UUID)
        assert str(config.tenant) == "12345678-1234-5678-1234-567812345678"

    def test_json_str_default_coerced(self) -> None:
        """A JSON str default for a Json field is parsed."""

        class Config(DotEnvConfig):
            flags: Json[dict[str, bool]] = Field(default='{"a": true}')

        config = Config.load_from_dict({})
        assert config.flags == {"a": True}

    def test_list_str_default_coerced(self) -> None:
        """A separated str default for a list field is split into a list."""

        class Config(DotEnvConfig):
            hosts: list[str] = Field(default="a,b,c")

        config = Config.load_from_dict({})
        assert config.hosts == ["a", "b", "c"]

    def test_path_str_default_resolved(self) -> None:
        """A Path str default is resolved like an env value."""

        class Config(DotEnvConfig):
            location: Path = Field(default="/tmp/dotenvmodel_default")

        config = Config.load_from_dict({})
        assert isinstance(config.location, Path)
        assert config.location.name == "dotenvmodel_default"

    def test_whitespace_str_default_for_int_still_raises(self) -> None:
        """A whitespace-only author default is literal content, not an unset external value."""

        class Config(DotEnvConfig):
            port: int = Field(default="   ")

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({})

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"PORT": "   "})


class TestDefaultCoercionFactory:
    """default_factory results that are str are coerced too."""

    def test_factory_returning_str_coerced(self) -> None:
        """A default_factory returning a str is coerced for non-str fields."""

        class Config(DotEnvConfig):
            api_key: SecretStr = Field(default_factory=lambda: "factory-secret")

        config = Config.load_from_dict({})
        assert isinstance(config.api_key, SecretStr)
        assert config.api_key.get_secret_value() == "factory-secret"


class TestTypedPathDefaultFinalization:
    """Typed Path defaults finalize once, without touching the declaration.

    A ``Path`` default value skips string coercion, so default resolution
    routes it through `_finalize_path()` itself. A ``str`` default for a
    ``Path`` field is finalized inside `coerce_value`, so the two branches
    must never both run.
    """

    def test_str_default_finalized_exactly_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A str default for a Path field resolves exactly once, never twice."""
        expected = (Path.home() / "dotenvmodel-once").resolve()
        resolve_calls = 0
        real_resolve = Path.resolve

        def counting_resolve(self: Path) -> Path:
            nonlocal resolve_calls
            resolve_calls += 1
            return real_resolve(self)

        monkeypatch.setattr(Path, "resolve", counting_resolve)

        class Config(DotEnvConfig):
            location: Path = Field(default="~/dotenvmodel-once")

        config = Config.load_from_dict({})
        assert config.location == expected
        assert resolve_calls == 1

    def test_field_declaration_default_stays_raw(self) -> None:
        """Loading finalizes the value, never the FieldInfo.default it came from."""

        class Config(DotEnvConfig):
            log_dir: Path = Field(default=Path("~/dotenvmodel-raw-declaration"))

        Config.load_from_dict({})

        (spec,) = Config.iter_fields()
        assert spec.field_info.default == Path("~/dotenvmodel-raw-declaration")
        assert not spec.field_info.default.is_absolute()

    def test_schema_rendering_preserves_raw_default_without_path_io(self) -> None:
        """Documentation rendering neither finalizes nor probes a Path default."""
        resolved = str(Path("~/raw-logs").expanduser().resolve())

        class Config(DotEnvConfig):
            log_dir: Path = Field(default=Path("~/raw-logs"), require_exists=True)

        def unexpected_path_io(_self: Path) -> None:
            raise AssertionError("schema rendering must not access the filesystem")

        # Rendering happens inside the patch context so a failure there cannot
        # leak the stubbed Path into pytest's own traceback rendering.
        with pytest.MonkeyPatch.context() as no_path_io:
            no_path_io.setattr(Path, "resolve", unexpected_path_io)
            no_path_io.setattr(Path, "exists", unexpected_path_io)

            output = Config.describe(truncate=False)
            example = Config.generate_env_example()

        assert "~/raw-logs" in output
        assert resolved not in output
        assert "~/raw-logs" in example


class TestDefaultCoercionUnwrapGate:
    """str defaults for str-ish types are NOT re-coerced (the unwrap gate)."""

    def test_optional_str_empty_default_stays_empty(self) -> None:
        """Optional[str] default='' stays '' (not re-coerced to None)."""

        class Config(DotEnvConfig):
            name: str | None = Field(default="")

        config = Config.load_from_dict({})
        assert config.name == ""

    def test_str_default_untouched(self) -> None:
        """A str default for a plain str field is returned as-is."""

        class Config(DotEnvConfig):
            name: str = Field(default="localhost")

        config = Config.load_from_dict({})
        assert config.name == "localhost"
        assert isinstance(config.name, str)

    def test_non_str_default_untouched(self) -> None:
        """Non-str defaults (int, bool, factory=list) bypass coercion entirely."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)
            debug: bool = Field(default=False)
            hosts: list[str] = Field(default_factory=list)

        config = Config.load_from_dict({})
        assert config.port == 8000
        assert isinstance(config.port, int)
        assert config.debug is False
        assert config.hosts == []


class TestEmptyExternalValueUsesDefault:
    """An empty external value is unset for a non-Optional field: its default applies.

    Coercing ``""`` yields ``None`` for these scalar types, so without the
    fallback a non-Optional field would silently load ``None`` — violating the
    declared type and bypassing the default, its factory, its string
    coercion, and its constraints.
    """

    def test_int_default_applies(self) -> None:
        """An empty value resolves the int default."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

        assert Config.load_from_dict({"PORT": ""}).port == 8000

    def test_empty_process_environment_value_uses_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The process-environment entry point distinguishes empty delivery from absence."""

        class Config(DotEnvConfig):
            port: int = Field(default=8000)
            label: str = Field(default="fallback")
            opt_label: str | None = Field(default="fallback")
            absent_label: str = Field(default="fallback")

        monkeypatch.setenv("PORT", "")
        monkeypatch.setenv("LABEL", "")
        monkeypatch.setenv("OPT_LABEL", "")
        monkeypatch.delenv("ABSENT_LABEL", raising=False)

        config = Config.load(read_dotfiles=False)
        assert config.port == 8000
        assert config.label == ""
        assert config.opt_label is None
        assert config.absent_label == "fallback"

    def test_empty_dotfile_value_distinguished_from_absent(self, tmp_path: Path) -> None:
        """A real .env file distinguishes KEY= from an absent key across scalar/str/Optional."""
        (tmp_path / ".env").write_text("PORT=\nLABEL=\nOPT_LABEL=\n")

        class Config(DotEnvConfig):
            port: int = Field(default=8000)
            label: str = Field(default="fallback")
            opt_label: str | None = Field(default="fallback")
            absent_label: str = Field(default="fallback")
            absent_opt: str | None = Field(default="fallback")

        config = Config.load(env_dir=tmp_path, read_environ=False)
        assert config.port == 8000
        assert config.label == ""
        assert config.opt_label is None
        assert config.absent_label == "fallback"
        assert config.absent_opt == "fallback"

    def test_float_default_applies(self) -> None:
        """An empty value resolves the float default."""

        class Config(DotEnvConfig):
            ratio: float = Field(default=0.5)

        assert Config.load_from_dict({"RATIO": ""}).ratio == 0.5

    def test_timedelta_default_applies(self) -> None:
        """An empty value resolves the timedelta default."""

        class Config(DotEnvConfig):
            ttl: timedelta = Field(default=timedelta(minutes=5))

        assert Config.load_from_dict({"TTL": ""}).ttl == timedelta(minutes=5)

    def test_default_factory_applies(self) -> None:
        """An empty value invokes the default_factory once and uses its result."""
        factory_calls: list[int] = []

        def factory() -> int:
            factory_calls.append(8000)
            return 8000

        class Config(DotEnvConfig):
            port: int = Field(default_factory=factory)

        assert Config.load_from_dict({"PORT": ""}).port == 8000
        assert factory_calls == [8000]

    def test_str_default_is_coerced(self) -> None:
        """A str default reached through an empty value is still coerced."""

        class Config(DotEnvConfig):
            port: int = Field(default="8000")

        assert Config.load_from_dict({"PORT": ""}).port == 8000

    def test_template_default_is_resolved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A string default reached through an empty value keeps its ``${VAR}`` template."""

        monkeypatch.setenv("DEFAULT_PORT", "8001")

        class Config(DotEnvConfig):
            port: int = Field(default="${DEFAULT_PORT}")

        assert Config.load_from_dict({"PORT": ""}).port == 8001

    def test_template_coercion_failure_masks_resolved_secret(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The empty-value fallback reports the template, not its secret resolution."""
        monkeypatch.setenv("SECRET_TOKEN", "supersecret123")

        class Config(DotEnvConfig):
            port: int = Field(default="${SECRET_TOKEN}")

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({"PORT": ""})

        assert exc_info.value.value == "${SECRET_TOKEN}"
        assert "supersecret123" not in str(exc_info.value)
        assert "${SECRET_TOKEN}" in str(exc_info.value)
        assert "supersecret123" not in "".join(traceback.format_exception(exc_info.value))
        seen: set[int] = set()
        stack: list[BaseException] = [exc_info.value]
        while stack:
            current = stack.pop()
            if id(current) in seen:
                continue
            seen.add(id(current))
            assert "supersecret123" not in str(current)
            val = getattr(current, "value", "")
            assert "supersecret123" not in str(val)
            assert "supersecret123" not in repr(val)
            if current.__cause__ is not None:
                stack.append(current.__cause__)
            if current.__context__ is not None:
                stack.append(current.__context__)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_default_is_validated(self) -> None:
        """The resolved default runs the same constraint checks as any other value."""

        class Config(DotEnvConfig):
            port: int = Field(default=0, ge=1)

        with pytest.raises(ConstraintViolationError):
            Config.load_from_dict({"PORT": ""})

    def test_optional_field_still_yields_none(self) -> None:
        """Optional fields keep their empty -> None contract even with a default."""

        class Config(DotEnvConfig):
            port: int | None = Field(default=8000)

        assert Config.load_from_dict({"PORT": ""}).port is None
