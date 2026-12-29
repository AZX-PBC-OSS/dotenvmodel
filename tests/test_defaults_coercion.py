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
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal, NoReturn
from uuid import UUID

import pytest
import typing_extensions

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    HttpUrl,
    Json,
    MultipleValidationErrors,
    PostgresDsn,
    SecretStr,
    TypeCoercionError,
)
from dotenvmodel._constants import SENSITIVE_MASK
from tests.conftest import assert_secret_absent_from_chain, forbid_path_filesystem_access

type LogPathList = list[Path]
type MaybeLogPathList = list[Path] | None
# Exercise the alias class that is distinct from typing.TypeAliasType on Python 3.12.
extensions_log_path_list = typing_extensions.TypeAliasType(  # noqa: UP040
    "extensions_log_path_list", list[Path]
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

        # Render while filesystem access is forbidden; assert afterwards so a
        # failure cannot make pytest's traceback rendering call a stub.
        with forbid_path_filesystem_access():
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
        assert_secret_absent_from_chain(exc_info.value, "supersecret123")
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


class TestTypedPathCollectionDefaults:
    """Typed ``Path`` defaults inside a collection finalize on every load.

    A collection default skips string coercion, so before this the elements
    loaded raw, unresolved, and without the field's path checks. Finalization
    rebuilds the container instead of writing into it, so neither
    ``FieldInfo.default`` nor a factory's own object is ever mutated.
    """

    def test_list_default_resolves_every_element(self) -> None:
        class Config(DotEnvConfig):
            log_dirs: list[Path] = Field(default=[Path("~/alpha"), Path("./beta")])

        config = Config.load_from_dict({})

        assert config.log_dirs == [
            (Path.home() / "alpha").resolve(),
            Path("./beta").expanduser().resolve(),
        ]
        (spec,) = Config.iter_fields()
        assert spec.field_info.default == [Path("~/alpha"), Path("./beta")]

    def test_set_default_resolves_and_deduplicates(self) -> None:
        class Config(DotEnvConfig):
            log_dirs: set[Path] = Field(default={Path("~"), Path(str(Path.home()) + "/")})

        config = Config.load_from_dict({})

        assert config.log_dirs == {Path.home().resolve()}

    def test_frozenset_default_resolves_every_element(self) -> None:
        class Config(DotEnvConfig):
            log_dirs: frozenset[Path] = Field(default=frozenset({Path("~/gamma")}))

        config = Config.load_from_dict({})

        assert config.log_dirs == frozenset({(Path.home() / "gamma").resolve()})

    def test_variadic_tuple_default_resolves_every_element(self) -> None:
        class Config(DotEnvConfig):
            log_dirs: tuple[Path, ...] = Field(default=(Path("~/delta"), Path("./epsilon")))

        config = Config.load_from_dict({})

        assert config.log_dirs == (
            (Path.home() / "delta").resolve(),
            Path("./epsilon").resolve(),
        )

    def test_fixed_tuple_default_finalizes_only_path_positions(self) -> None:
        class Config(DotEnvConfig):
            pair: tuple[Path, str] = Field(default=(Path("~/zeta"), "~/not-a-path"))

        config = Config.load_from_dict({})

        assert config.pair == ((Path.home() / "zeta").resolve(), "~/not-a-path")

    def test_dict_default_resolves_keys_and_values(self) -> None:
        class Config(DotEnvConfig):
            mounts: dict[Path, Path] = Field(
                default={Path("~/src"): Path("~/eta"), Path("./dst"): Path("~/theta")}
            )

        config = Config.load_from_dict({})

        assert config.mounts == {
            (Path.home() / "src").resolve(): (Path.home() / "eta").resolve(),
            Path("./dst").resolve(): (Path.home() / "theta").resolve(),
        }

    def test_last_dict_entry_wins_when_keys_resolve_to_the_same_target(self) -> None:
        first_key = Path.home() / "iota"
        second_key = Path.home() / "elsewhere" / ".." / "iota"
        assert first_key != second_key

        class Config(DotEnvConfig):
            mounts: dict[Path, str] = Field(default={first_key: "first", second_key: "second"})

        config = Config.load_from_dict({})

        assert config.mounts == {first_key.resolve(): "second"}

    def test_nested_collection_default_resolves_each_leaf(self) -> None:
        class Config(DotEnvConfig):
            groups: dict[str, list[Path]] = Field(
                default={"logs": [Path("~/kappa")], "cache": [Path("./lambda")]}
            )

        config = Config.load_from_dict({})

        assert config.groups == {
            "logs": [(Path.home() / "kappa").resolve()],
            "cache": [Path("./lambda").resolve()],
        }

    def test_literal_default_container_is_not_mutated(self) -> None:
        declared = [Path("~/mu")]

        class Config(DotEnvConfig):
            log_dirs: list[Path] = Field(default=declared)

        Config.load_from_dict({})

        assert declared == [Path("~/mu")]

    def test_str_default_is_finalized_exactly_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        expected = [(Path.home() / "one").resolve(), (Path.home() / "two").resolve()]
        resolve_calls = 0
        real_resolve = Path.resolve

        def counting_resolve(self: Path) -> Path:
            nonlocal resolve_calls
            resolve_calls += 1
            return real_resolve(self)

        monkeypatch.setattr(Path, "resolve", counting_resolve)

        class Config(DotEnvConfig):
            log_dirs: list[Path] = Field(default="~/one,~/two")

        config = Config.load_from_dict({})

        assert config.log_dirs == expected
        assert resolve_calls == 2

    def test_collection_defaults_render_without_path_io(self) -> None:
        """A collection of Path defaults is rendered, never finalized, for documentation."""

        class Config(DotEnvConfig):
            log_dirs: list[Path] = Field(default=[Path("~/mu")], require_dir=True)

        with forbid_path_filesystem_access():
            rows = Config.describe_fields(truncate=False)
            output = Config.describe(truncate=False)
            example = Config.generate_env_example()

        assert rows[0].constraints == "require_dir=True"
        assert "~/mu" in output
        assert "~/mu" in example

    def test_kind_check_applies_to_each_element(self, tmp_path: Path) -> None:
        target = tmp_path / "present.pem"
        target.write_text("pem", encoding="utf-8")

        class Config(DotEnvConfig):
            certs: list[Path] = Field(default=[target], require_file=True)

        assert Config.load_from_dict({}).certs == [target]

    def test_leaf_failure_names_the_element_position(self, tmp_path: Path) -> None:
        present = tmp_path / "present.pem"
        present.write_text("pem", encoding="utf-8")
        missing = tmp_path / "missing.pem"

        class Config(DotEnvConfig):
            certs: list[Path] = Field(default=[present, missing], require_file=True)

        with pytest.raises(TypeCoercionError, match="list element at index 1") as exc_info:
            Config.load_from_dict({})

        assert "does not exist" in str(exc_info.value)

    def test_nested_leaf_failure_names_every_position(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing.pem"

        class Config(DotEnvConfig):
            certs_by_host: dict[str, list[Path]] = Field(
                default={"alpha": [missing]}, require_file=True
            )

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({})

        message = str(exc_info.value)
        assert "dict value at entry 0" in message
        assert "list element at index 0" in message

    def test_sensitive_leaf_failure_masks_the_path_and_detaches_the_chain(
        self, tmp_path: Path
    ) -> None:
        secret_path = str(tmp_path / "secret.pem")

        class Config(DotEnvConfig):
            certs: list[Path] = Field(
                default=[Path(secret_path)], require_file=True, sensitive=True
            )

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                Config.load_from_dict({})

        assert_secret_absent_from_chain(exc_info.value, secret_path)
        assert "list element at index 0" in str(exc_info.value)
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_secret_sibling_masks_a_path_default_failure(self, tmp_path: Path) -> None:
        """Type-derived sensitivity reaches a Path leaf of a typed collection default."""
        secret_path = tmp_path / "missing-secret.pem"

        class Config(DotEnvConfig):
            pair: tuple[Path, SecretStr] = Field(
                default=(secret_path, SecretStr("sibling-secret")),
                require_file=True,
            )

        try:
            raise RuntimeError(f"ambient failure containing {secret_path}")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                Config.load_from_dict({})

        assert_secret_absent_from_chain(exc_info.value, str(secret_path), "sibling-secret")
        assert "tuple element at index 0" in str(exc_info.value)
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_non_sensitive_kind_check_failure_propagates_unchanged(self, tmp_path: Path) -> None:
        target = tmp_path / "any.pem"
        target.write_text("pem", encoding="utf-8")
        called = False

        class Config(DotEnvConfig):
            certs: list[Path] = Field(default=[target], require_file=True)

        def fail_stat(_self: Path) -> NoReturn:
            nonlocal called
            called = True
            raise PermissionError(f"cannot stat {tmp_path}")

        with pytest.MonkeyPatch.context() as kind_failure:
            kind_failure.setattr(Path, "stat", fail_stat)
            with pytest.raises(PermissionError, match="cannot stat"):
                Config.load_from_dict({})

        assert called is True

    def test_alias_default_finalizes(self) -> None:
        class Config(DotEnvConfig):
            log_dirs: LogPathList = Field(default=[Path("~/omicron")])

        assert Config.load_from_dict({}).log_dirs == [(Path.home() / "omicron").resolve()]

    def test_optional_alias_default_finalizes(self) -> None:
        class Config(DotEnvConfig):
            log_dirs: MaybeLogPathList = Field(default=[Path("~/pi")])

        assert Config.load_from_dict({}).log_dirs == [(Path.home() / "pi").resolve()]

    def test_typing_extensions_alias_default_finalizes(self) -> None:
        class Config(DotEnvConfig):
            log_dirs: extensions_log_path_list = Field(default=[Path("~/rho")])

        assert Config.load_from_dict({}).log_dirs == [(Path.home() / "rho").resolve()]

    def test_collection_kind_check_runs_without_validation(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            certs: list[Path] = Field(default=[tmp_path], require_file=True)

        with pytest.raises(TypeCoercionError, match="is not a file"):
            Config.load_from_dict({}, validate=False)

    def test_mismatched_default_elements_pass_through(self) -> None:
        """Author-supplied defaults are lenient, unlike external input."""

        class Config(DotEnvConfig):
            log_dirs: list[Path] = Field(default=[Path("~/nu"), None, "raw-text"])

        assert Config.load_from_dict({}).log_dirs == [
            (Path.home() / "nu").resolve(),
            None,
            "raw-text",
        ]

    def test_factory_returning_a_mismatched_container_passes_through(self) -> None:
        """An unexpected container shape loads unchanged rather than newly failing."""
        shared: dict[str, str] = {}

        class Config(DotEnvConfig):
            log_dirs: list[Path] = Field(default_factory=lambda: shared)

        assert Config.load_from_dict({}).log_dirs is shared

    def test_collection_default_anchors_each_element_to_the_env_dir(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "EDR_DEF_LIST_"
            log_dirs: list[Path] = Field(
                default=[Path("var/logs"), Path("var/cache")],
                resolve_relative_to="env_dir",
            )

        config = Config.load(env_dir=tmp_path, read_dotfiles=False)

        assert config.log_dirs == [
            (tmp_path / "var/logs").resolve(),
            (tmp_path / "var/cache").resolve(),
        ]

    def test_string_collection_default_anchors_to_the_env_dir(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "EDR_DEF_STR_"
            log_dirs: list[Path] = Field(
                default="var/logs,var/cache", resolve_relative_to="env_dir"
            )

        config = Config.load(env_dir=tmp_path, read_dotfiles=False)

        assert config.log_dirs == [
            (tmp_path / "var/logs").resolve(),
            (tmp_path / "var/cache").resolve(),
        ]

    def test_a_shared_literal_default_resolves_independently_per_env_dir(
        self, tmp_path: Path
    ) -> None:
        declared = [Path("var/logs")]

        class Config(DotEnvConfig):
            env_prefix = "EDR_DEF_SHARED_"
            log_dirs: list[Path] = Field(default=declared, resolve_relative_to="env_dir")

        first = Config.load(env_dir=tmp_path / "one", read_dotfiles=False)
        second = Config.load(env_dir=tmp_path / "two", read_dotfiles=False)

        assert first.log_dirs == [(tmp_path / "one/var/logs").resolve()]
        assert second.log_dirs == [(tmp_path / "two/var/logs").resolve()]
        assert declared == [Path("var/logs")]

    def test_a_shared_factory_container_resolves_independently_per_env_dir(
        self, tmp_path: Path
    ) -> None:
        shared: list[Path] = [Path("var/logs")]

        class Config(DotEnvConfig):
            env_prefix = "EDR_DEF_FACTORY_"
            log_dirs: list[Path] = Field(
                default_factory=lambda: shared, resolve_relative_to="env_dir"
            )

        first = Config.load(env_dir=tmp_path / "one", read_dotfiles=False)
        second = Config.load(env_dir=tmp_path / "two", read_dotfiles=False)

        assert first.log_dirs == [(tmp_path / "one/var/logs").resolve()]
        assert second.log_dirs == [(tmp_path / "two/var/logs").resolve()]
        assert shared == [Path("var/logs")]

    def test_a_nested_collection_default_anchors_to_the_env_dir(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "EDR_DEF_NESTED_"
            groups: dict[str, list[Path]] = Field(
                default={"logs": [Path("var/logs")]}, resolve_relative_to="env_dir"
            )

        config = Config.load(env_dir=tmp_path, read_dotfiles=False)

        assert config.groups == {"logs": [(tmp_path / "var/logs").resolve()]}

    @pytest.mark.parametrize(
        ("field_type", "default_value", "shape"),
        [
            pytest.param(set[Path], {Path("var/logs")}, "set", id="set"),
            pytest.param(
                frozenset[Path], frozenset({Path("var/logs")}), "frozenset", id="frozenset"
            ),
            pytest.param(tuple[Path, ...], (Path("var/logs"),), "tuple", id="variadic-tuple"),
            pytest.param(
                tuple[Path, str], (Path("var/logs"), "raw"), "fixed-tuple", id="fixed-tuple"
            ),
            pytest.param(dict[Path, str], {Path("var/logs"): "value"}, "dict-key", id="dict-key"),
        ],
    )
    def test_each_collection_default_shape_anchors_to_the_env_dir(
        self, tmp_path: Path, field_type: Any, default_value: Any, shape: str
    ) -> None:
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "env_prefix": "EDR_DEF_SHAPES_",
                "__annotations__": {"value": field_type},
                "value": Field(default=default_value, resolve_relative_to="env_dir"),
            },
        )
        anchored = (tmp_path / "var/logs").resolve()

        config: Any = config_cls.load(env_dir=tmp_path, read_dotfiles=False, read_environ=False)

        assert (
            config.value
            == {
                "set": {anchored},
                "frozenset": frozenset({anchored}),
                "tuple": (anchored,),
                "fixed-tuple": (anchored, "raw"),
                "dict-key": {anchored: "value"},
            }[shape]
        )
        assert (
            default_value
            == {
                "set": {Path("var/logs")},
                "frozenset": frozenset({Path("var/logs")}),
                "tuple": (Path("var/logs"),),
                "fixed-tuple": (Path("var/logs"), "raw"),
                "dict-key": {Path("var/logs"): "value"},
            }[shape]
        )

    @pytest.mark.parametrize(
        ("field_type", "default_value"),
        [
            pytest.param(set[Path], [Path("var/a")], id="list-for-set"),
            pytest.param(frozenset[Path], {Path("var/a")}, id="set-for-frozenset"),
            pytest.param(tuple[Path, ...], [Path("var/a")], id="list-for-tuple"),
            pytest.param(tuple[Path, Path], (Path("var/a"),), id="short-fixed-tuple"),
            pytest.param(dict[str, Path], [("a", Path("var/a"))], id="list-for-dict"),
        ],
    )
    def test_a_default_with_a_mismatched_container_shape_passes_through(
        self, tmp_path: Path, field_type: Any, default_value: Any
    ) -> None:
        """Author-supplied data is lenient: a shape the annotation cannot hold loads as is."""
        # The annotation is a test parameter, so the class is built from it
        # directly instead of writing a type expression pyright cannot read.
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "env_prefix": "EDR_DEF_SHAPE_",
                "__annotations__": {"value": field_type},
                "value": Field(default=default_value, resolve_relative_to="env_dir"),
            },
        )

        config: Any = config_cls.load(env_dir=tmp_path, read_dotfiles=False)

        assert config.value == default_value


class TestDefaultCoercionDisjointLiteralUnion:
    """A union's string default uses the Literal-first path; typed defaults stay verbatim."""

    def test_a_string_default_matching_a_member_resolves_the_member(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default="auto")

        assert Config.load_from_dict({}).worker == "auto"

    def test_a_string_default_for_the_scalar_arm_coerces(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default="4")

        result = Config.load_from_dict({}).worker

        assert result == 4
        assert type(result) is int

    def test_a_declared_whitespace_member_is_a_string_default(self) -> None:
        class Config(DotEnvConfig):
            value: int | Literal["   "] = Field(default="   ")

        assert Config.load_from_dict({}).value == "   "

    def test_a_typed_default_passes_verbatim_to_validation(self) -> None:
        released = date(2025, 1, 15)

        class Config(DotEnvConfig):
            day: date | Literal["never"] = Field(default=released)

        assert Config.load_from_dict({}).day is released

    def test_a_string_default_matching_no_arm_fails(self) -> None:
        class Config(DotEnvConfig):
            worker: int | Literal["auto"] = Field(default="soon")

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({})


class TestNonOptionalEmptyStringDefaultRejected:
    """Non-Optional string defaults that coerce to None must fail coercion."""

    @pytest.mark.parametrize(
        ("field_type", "field_kwargs", "is_sensitive"),
        [
            pytest.param(int, {"default": "", "ge": 1}, False, id="int"),
            pytest.param(Path, {"default": "", "require_exists": True}, False, id="path"),
            pytest.param(SecretStr, {"default": "", "reject_blank": True}, True, id="secretstr"),
            pytest.param(PostgresDsn, {"default": ""}, True, id="postgres-dsn"),
            pytest.param(HttpUrl, {"default": ""}, True, id="http-url"),
            pytest.param(
                int | Literal["auto"], {"default": "", "ge": 1}, False, id="disjoint-union"
            ),
            pytest.param(Json[int], {"default": ""}, False, id="json-scalar"),
        ],
    )
    def test_empty_string_default_rejected_for_non_optional_types(
        self,
        field_type: Any,
        field_kwargs: dict[str, Any],
        is_sensitive: bool,
    ) -> None:
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {
                "__annotations__": {"value": field_type},
                "value": Field(**field_kwargs),
            },
        )

        with pytest.raises(TypeCoercionError) as exc_info:
            config_cls.load_from_dict({})

        err = exc_info.value
        assert err.field_name == "value"
        if is_sensitive:
            assert SENSITIVE_MASK in str(err)
            assert err.__cause__ is None
            assert err.__context__ is None

    def test_empty_string_defaults_aggregate_across_non_optional_fields(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default="", ge=1)
            key: SecretStr = Field(default="", reject_blank=True)
            path: Path = Field(default="", require_exists=True)

        with pytest.raises(MultipleValidationErrors) as exc_info:
            Config.load_from_dict({})

        errors = exc_info.value.errors
        assert [error.field_name for error in errors] == ["port", "key", "path"]
        assert all(isinstance(error, TypeCoercionError) for error in errors)

    def test_template_default_resolving_to_empty_rejected_with_template_reported(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default="${APP_PORT}")

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load(read_dotfiles=False, read_environ=False)

        err = exc_info.value
        assert err.value == "${APP_PORT}"
        assert "${APP_PORT}" in str(err)
        assert err.__cause__ is None
        assert err.__context__ is None

    @pytest.mark.parametrize(
        "default_value",
        [pytest.param("", id="empty-literal"), pytest.param("${APP_PORT}", id="empty-template")],
    )
    def test_sensitive_empty_default_masks_error_and_detaches_chain(
        self, default_value: str
    ) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=default_value, sensitive=True)

        try:
            raise RuntimeError("ambient-secret-context")
        except RuntimeError:
            with pytest.raises(TypeCoercionError) as exc_info:
                Config.load(read_dotfiles=False, read_environ=False)

        err = exc_info.value
        assert err.value == SENSITIVE_MASK
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "ambient-secret-context")

    def test_factory_returning_empty_string_rejected_for_non_optional_scalar(self) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default_factory=lambda: "", ge=1)

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_from_dict({})

        assert exc_info.value.field_name == "port"

    def test_optional_empty_string_default_still_resolves_none(self) -> None:
        """Control: Optional non-str fields keep the empty default -> None contract."""

        class Config(DotEnvConfig):
            port: int | None = Field(default="")

        assert Config.load_from_dict({}).port is None

    def test_bool_empty_string_default_stays_false(self) -> None:
        """Control: an empty default on a non-Optional bool coerces to False, not None."""

        class Config(DotEnvConfig):
            debug: bool = Field(default="")

        config = Config.load_from_dict({})
        assert config.debug is False
