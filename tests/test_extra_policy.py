"""Tests for the class-level ``extra_policy`` unknown-key handling.

``extra_policy`` turns the load's prefix scope into a checked namespace:
``"ignore"`` (the default) does not scan, ``"warn"`` logs one names-only
warning per load, and ``"forbid"`` raises an ``UnknownFieldError`` per unknown
key. The policy of the class a caller loads governs its whole nested tree, and
a strict policy needs a non-empty ``env_prefix`` whenever the load reads the
process environment.
"""

import os
from pathlib import Path
from typing import Any, Literal

import pytest

from dotenvmodel import (
    DotEnvConfig,
    Field,
    MultipleValidationErrors,
    UnknownFieldError,
    ValidationError,
)
from dotenvmodel.exceptions import ConstraintViolationError


@pytest.fixture(autouse=True)
def _isolate_prefixed_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip ambient ``APP_*`` variables so ``APP_``-scoped tests stay isolated.

    The module's ``APP_``-prefixed scans read ``os.environ`` — an ambient
    ``APP_ENV`` or ``APP_PORT`` would silently join the scan (and, under
    ``forbid``, fail a load the test expects to succeed). Each test sets
    exactly the keys it exercises; anything else under the prefix is removed
    and restored by ``monkeypatch`` after the test.
    """
    for name in list(os.environ):
        if name.startswith("APP_"):
            monkeypatch.delenv(name)


def _simple_config(
    *,
    policy: Literal["ignore", "warn", "forbid"] = "ignore",
    prefix: str = "APP_",
) -> type[Any]:
    """A prefixed config class with an int ``port`` field and the given policy."""

    class Config(DotEnvConfig):
        env_prefix = prefix
        extra_policy = policy
        port: int = Field(default=1)

    return Config


def _nested_configs(
    root_policy: Literal["ignore", "warn", "forbid"],
    nested_policy: Literal["ignore", "warn", "forbid"],
) -> tuple[type[Any], type[Any]]:
    """A root class holding one nested config, each with its own policy."""

    class Nested(DotEnvConfig):
        env_prefix = "APP_DB_"
        extra_policy = nested_policy
        host: str = Field(default="localhost")

    class Root(DotEnvConfig):
        env_prefix = "APP_"
        extra_policy = root_policy
        db: Nested = Field(default_factory=Nested)

    return Root, Nested


class TestIgnorePolicy:
    def test_unknown_prefixed_variable_is_ignored_without_warning(
        self, monkeypatch, caplog
    ) -> None:
        """An unknown prefixed variable is simply invisible under the default policy."""
        config_cls = _simple_config()

        monkeypatch.delenv("APP_PORT", raising=False)
        monkeypatch.setenv("APP_TYPO", "1")
        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load(read_dotfiles=False)

        assert config.port == 1
        assert caplog.records == []


class TestWarnPolicy:
    def test_one_warning_lists_unknown_keys_sorted(self, monkeypatch, caplog) -> None:
        config_cls = _simple_config(policy="warn")

        monkeypatch.setenv("APP_ZEBRA", "1")
        monkeypatch.setenv("APP_ALPHA", "2")
        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config_cls.load(read_dotfiles=False)

        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert message.index("APP_ALPHA") < message.index("APP_ZEBRA")

    def test_warning_names_keys_without_values(self, monkeypatch, caplog) -> None:
        """A stray secret in an unknown variable must not reach the log."""
        config_cls = _simple_config(policy="warn")

        monkeypatch.setenv("APP_LEAKED_SECRET", "hunter2")
        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config_cls.load(read_dotfiles=False)

        message = " ".join(record.getMessage() for record in caplog.records)
        assert "APP_LEAKED_SECRET" in message
        assert "hunter2" not in message

    def test_no_warning_when_every_key_is_recognized(self, tmp_path: Path, caplog) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "warn"
            port: int = Field(default=1)
            db_url: str = Field(default="", alias="APP_DATABASE_URL")

        (tmp_path / ".env").write_text("APP_PORT=2\nAPP_DATABASE_URL=postgres://db\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.port == 2
        assert config.db_url == "postgres://db"
        assert caplog.records == []


class TestForbidPolicy:
    def test_unknown_key_raises_a_values_free_error(self) -> None:
        config_cls = _simple_config(policy="forbid")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({"APP_PORT": "2", "APP_PROT": "9000"})

        error = exc_info.value
        assert error.env_var_name == "APP_PROT"
        assert error.field_name == "APP_PROT"
        assert error.value is None
        assert isinstance(error, ValidationError)
        assert "APP_PROT" in str(error)
        assert "9000" not in str(error)

    def test_multiple_unknown_keys_aggregate_sorted(self) -> None:
        config_cls = _simple_config(policy="forbid")

        with pytest.raises(MultipleValidationErrors) as exc_info:
            config_cls.load_from_dict({"APP_ZED": "1", "APP_ALPHA": "2"})

        assert [error.env_var_name for error in exc_info.value.errors] == [
            "APP_ALPHA",
            "APP_ZED",
        ]
        assert all(isinstance(error, UnknownFieldError) for error in exc_info.value.errors)

    def test_unknown_keys_aggregate_with_field_errors(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            port: int = Field(default=1, le=10)

        with pytest.raises(MultipleValidationErrors) as exc_info:
            Config.load_from_dict({"APP_PORT": "999", "APP_TYPO": "1"})

        errors = exc_info.value.errors
        assert len(errors) == 2
        assert [e.env_var_name for e in errors if isinstance(e, UnknownFieldError)] == ["APP_TYPO"]
        assert any(isinstance(e, ConstraintViolationError) for e in errors)

    def test_reload_enforces_the_policy(self, monkeypatch) -> None:
        config_cls = _simple_config(policy="forbid")
        config = config_cls.load(read_dotfiles=False)

        monkeypatch.setenv("APP_TYPO", "1")
        with pytest.raises(UnknownFieldError):
            config.reload()

    @pytest.mark.parametrize("policy", ["warn", "forbid"])
    def test_validate_false_bypasses_enforcement(
        self, policy: Literal["warn", "forbid"], caplog
    ) -> None:
        config_cls = _simple_config(policy=policy)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load_from_dict({"APP_PORT": "2", "APP_TYPO": "1"}, validate=False)

        assert config.port == 2
        assert caplog.records == []


class TestNestedTree:
    def test_root_policy_covers_nested_prefixes(self) -> None:
        root_cls, _ = _nested_configs("forbid", "ignore")

        with pytest.raises(UnknownFieldError) as exc_info:
            root_cls.load_from_dict({"APP_DB_TYPO": "1"})

        assert exc_info.value.env_var_name == "APP_DB_TYPO"

    def test_nested_policy_is_not_applied_during_a_root_load(self) -> None:
        root_cls, _ = _nested_configs("ignore", "forbid")

        config = root_cls.load_from_dict({"APP_DB_TYPO": "1"})

        assert config.db.host == "localhost"

    def test_nested_class_loaded_directly_uses_its_own_policy(self) -> None:
        _, nested_cls = _nested_configs("ignore", "forbid")

        with pytest.raises(UnknownFieldError) as exc_info:
            nested_cls.load_from_dict({"APP_DB_TYPO": "1"})

        assert exc_info.value.env_var_name == "APP_DB_TYPO"

    def test_one_warning_per_root_load(self, caplog) -> None:
        """A nested load must not emit its own duplicate warning."""
        root_cls, _ = _nested_configs("warn", "warn")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            root_cls.load_from_dict({"APP_DB_TYPO": "1"})

        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "APP_DB_TYPO" in warnings[0].getMessage()

    def test_deeply_nested_leaf_names_are_recognized(self) -> None:
        """The root policy's schema walk reaches leaves below the first nested level."""

        class Inner(DotEnvConfig):
            env_prefix = "APP_DEEP_INNER_"
            value: int = Field(default=7)

        class Mid(DotEnvConfig):
            env_prefix = "APP_DEEP_MID_"
            inner: Inner = Field(default_factory=Inner)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            mid: Mid = Field(default_factory=Mid)

        config = Root.load_from_dict({"APP_DEEP_INNER_VALUE": "42"})

        assert config.mid.inner.value == 42

    def test_optional_nested_field_is_a_leaf_for_the_scan(self) -> None:
        """Mirrors the loader: `Optional[Nested]` never loads, so its names are unknown."""

        class Nested(DotEnvConfig):
            env_prefix = "APP_NESTED_"
            port: int = Field(default=1)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            nested: Nested | None = Field(default=None)

        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load_from_dict({"APP_NESTED_PORT": "2"})

        assert exc_info.value.env_var_name == "APP_NESTED_PORT"


class TestCandidateScope:
    def test_dict_field_name_in_prefix_scope_is_recognized(self) -> None:
        """A dict key consumed through the field-name fallback is not an extra key."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            APP_PORT: int = Field(default=1)

        config = Config.load_from_dict({"APP_PORT": "2"})

        assert config.APP_PORT == 2

    def test_environment_load_does_not_use_the_dict_field_name_fallback(self, monkeypatch) -> None:
        """The Python field-name fallback is source-specific to dictionary loads."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            APP_PORT: int = Field(default=1)

        monkeypatch.setenv("APP_PORT", "2")

        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load(read_dotfiles=False)

        assert exc_info.value.env_var_name == "APP_PORT"

    def test_absolute_alias_in_scope_is_recognized(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            db_url: str = Field(default="", alias="APP_DATABASE_URL")

        assert Config.load_from_dict({"APP_DATABASE_URL": "postgres://db"}).db_url == (
            "postgres://db"
        )

    def test_selector_variable_is_exempt(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            extra_policy = "forbid"
            port: int = Field(default=1)

        monkeypatch.setenv("APP_ENVIRONMENT", "prod")

        assert Config.load(read_dotfiles=False).loaded_with().env == "prod"

    def test_nested_selector_variable_is_unknown_during_a_root_load(self) -> None:
        """Only the root selector is read; an inert nested selector is an unknown key."""

        class Nested(DotEnvConfig):
            env_prefix = "APP_DB_"
            env_selector_var = "APP_DB_ENVIRONMENT"
            host: str = Field(default="localhost")

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            db: Nested = Field(default_factory=Nested)

        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load_from_dict({"APP_DB_ENVIRONMENT": "prod"})

        assert exc_info.value.env_var_name == "APP_DB_ENVIRONMENT"

    def test_nested_prefix_outside_the_root_prefix_is_in_scope(self) -> None:
        """The candidate scope is the union of every prefix in the tree."""

        class Nested(DotEnvConfig):
            env_prefix = "DB_"
            host: str = Field(default="localhost")

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            db: Nested = Field(default_factory=Nested)

        assert Root.load_from_dict({"DB_HOST": "db.internal"}).db.host == "db.internal"

        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load_from_dict({"DB_TYPO": "1"})

        assert exc_info.value.env_var_name == "DB_TYPO"

    def test_key_outside_the_prefix_scope_is_ignored(self) -> None:
        config_cls = _simple_config(policy="forbid")

        assert config_cls.load_from_dict({"APP_PORT": "2", "UNRELATED": "x"}).port == 2

    def test_dotfile_keys_are_inspected_when_the_process_env_wins(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        config_cls = _simple_config(policy="forbid")
        (tmp_path / ".env").write_text("APP_PORT=1111\nAPP_TYPO=1\n")
        monkeypatch.setenv("APP_PORT", "2222")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(env_dir=tmp_path)

        assert exc_info.value.env_var_name == "APP_TYPO"

    def test_process_env_keys_are_inspected_when_dotfiles_win(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        config_cls = _simple_config(policy="forbid")
        (tmp_path / ".env").write_text("APP_PORT=1111\n")
        monkeypatch.setenv("APP_TYPO", "1")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(env_dir=tmp_path, override=True)

        assert exc_info.value.env_var_name == "APP_TYPO"

    def test_read_environ_false_ignores_process_env_unknowns(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        config_cls = _simple_config(policy="forbid")
        (tmp_path / ".env").write_text("APP_PORT=1111\n")
        monkeypatch.setenv("APP_TYPO", "1")

        assert config_cls.load(env_dir=tmp_path, read_environ=False).port == 1111

    def test_interpolation_helper_in_prefix_scope_is_reported(self, tmp_path: Path) -> None:
        """A ``${VAR}`` helper inside the checked prefix is not a declared field input."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            url: str = Field(default="${APP_BASE_URL}/api")

        (tmp_path / ".env").write_text("APP_BASE_URL=https://example.com\n")

        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load(env_dir=tmp_path, read_environ=False)

        assert exc_info.value.env_var_name == "APP_BASE_URL"

    def test_dict_load_only_inspects_the_dict(self, monkeypatch) -> None:
        config_cls = _simple_config(policy="forbid")
        monkeypatch.setenv("APP_TYPO", "1")

        assert config_cls.load_from_dict({"APP_PORT": "2"}).port == 2


class TestPrefixRequirement:
    def test_strict_policy_without_prefix_is_rejected_by_load(self) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)

        with pytest.raises(ValueError, match="env_prefix"):
            Strict.load(read_dotfiles=False)

    def test_strict_policy_without_prefix_is_rejected_by_reload(self) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)

        config = Strict.load_from_dict({}, validate=False)

        with pytest.raises(ValueError, match="env_prefix"):
            config.reload(read_dotfiles=False, read_environ=True)

    def test_dotfile_only_load_needs_no_prefix(self, tmp_path: Path) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)

        (tmp_path / ".env").write_text("PORT=5\n")

        assert Strict.load(env_dir=tmp_path, read_environ=False).port == 5

    def test_unprefixed_dotfile_load_still_reports_unknown_keys(self, tmp_path: Path) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)

        (tmp_path / ".env").write_text("PORT=5\nBOGUS=1\n")

        with pytest.raises(UnknownFieldError) as exc_info:
            Strict.load(env_dir=tmp_path, read_environ=False)

        assert exc_info.value.env_var_name == "BOGUS"

    def test_strict_mixin_base_may_omit_the_prefix(self) -> None:
        class StrictBase(DotEnvConfig):
            extra_policy = "forbid"

        class App(StrictBase):
            env_prefix = "APP_"
            port: int = Field(default=1)

        assert App.load_from_dict({"APP_PORT": "2"}).port == 2

    def test_dict_load_without_prefix_loads_and_interpolates_from_environ(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)
            url: str = Field(default="${DOTENVMODEL_TEST_BASE}/api")

        monkeypatch.setenv("DOTENVMODEL_TEST_BASE", "https://example.com")
        monkeypatch.setenv("DOTENVMODEL_AMBIENT_UNRELATED", "ignored")

        config = Strict.load_from_dict({"PORT": "2"})

        assert config.port == 2
        assert config.url == "https://example.com/api"

    def test_dict_load_without_prefix_enforces_warn_policy(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "warn"
            port: int = Field(default=1)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = Strict.load_from_dict({"PORT": "2", "BOGUS": "secret-val"})

        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert config.port == 2
        assert len(warnings) == 1
        assert "BOGUS" in warnings[0].getMessage()
        assert "secret-val" not in warnings[0].getMessage()

    def test_dict_load_without_prefix_enforces_forbid_policy(self) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)

        with pytest.raises(UnknownFieldError) as exc_info:
            Strict.load_from_dict({"PORT": "2", "BOGUS": "secret-val"})

        assert exc_info.value.env_var_name == "BOGUS"
        assert "secret-val" not in str(exc_info.value)


class TestPolicyClassSetting:
    def test_not_discovered_as_a_field(self) -> None:
        class Config(DotEnvConfig):
            extra_policy = "warn"
            port: int = Field(default=1)

        assert "extra_policy" not in Config.get_fields()

    def test_invalid_value_rejected_at_class_definition(self) -> None:
        with pytest.raises(TypeError, match="extra_policy"):
            # Deliberately invalid value: exercises the class-definition guard.
            class Config(DotEnvConfig):
                extra_policy: str = "forbide"  # type: ignore[assignment]  # ty: ignore[incompatible-attribute-override]
                port: int = Field(default=1)

    def test_inherited_by_subclass(self) -> None:
        class Base(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"

        class Child(Base):
            port: int = Field(default=1)

        with pytest.raises(UnknownFieldError):
            Child.load_from_dict({"APP_TYPO": "1"})
