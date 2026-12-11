"""Tests for the class-level ``env_selector_var`` environment selector.

The selector adds a tier above ``ENV`` so a prefixed config class can name the
process environment variable that picks its cascade environment (for example
``APP_ENV``) instead of sharing the process-wide ``ENV``. It is load-control
configuration, not a field value: it is read from ``os.environ`` even with
``read_environ=False`` and never prepends ``env_prefix``.
"""

from pathlib import Path

import pytest

from dotenvmodel import DotEnvConfig, Field
from dotenvmodel.loading import resolve_env_name, resolve_load_params

SELECTOR_VAR = "DOTENVMODEL_TEST_SELECTOR"


class TestSelectorResolution:
    """resolve_env_name()/resolve_load_params(): selector > ENV > "dev"."""

    def test_selector_wins_over_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(SELECTOR_VAR, "prod")
        monkeypatch.setenv("ENV", "staging")

        assert resolve_env_name(None, env_selector_var=SELECTOR_VAR) == "prod"
        assert resolve_load_params(None, env_selector_var=SELECTOR_VAR).env == "prod"

    def test_unset_selector_falls_through_to_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(SELECTOR_VAR, raising=False)
        monkeypatch.setenv("ENV", "staging")

        assert resolve_env_name(None, env_selector_var=SELECTOR_VAR) == "staging"

    def test_empty_selector_falls_through_to_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(SELECTOR_VAR, "")
        monkeypatch.setenv("ENV", "staging")

        assert resolve_env_name(None, env_selector_var=SELECTOR_VAR) == "staging"

    def test_empty_selector_and_empty_env_resolve_to_dev(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(SELECTOR_VAR, "")
        monkeypatch.setenv("ENV", "")

        assert resolve_env_name(None, env_selector_var=SELECTOR_VAR) == "dev"

    def test_explicit_env_beats_the_selector(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # An explicit environment must not even consult the selector: its
        # invalid value cannot override or veto the caller's explicit choice.
        monkeypatch.setenv(SELECTOR_VAR, "../etc")

        assert resolve_env_name("dev", env_selector_var=SELECTOR_VAR) == "dev"
        assert resolve_load_params("dev", env_selector_var=SELECTOR_VAR).env == "dev"

    def test_invalid_selector_value_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(SELECTOR_VAR, "../etc")

        with pytest.raises(ValueError, match="Invalid environment name"):
            resolve_env_name(None, env_selector_var=SELECTOR_VAR)


class TestSelectorLoad:
    """load()/reload() resolve the environment through the class's selector.

    The cascade tests load with ``read_environ=False`` so an ambient variable
    sharing a field name cannot shadow the value the chosen ``.env.{env}``
    file supplies; the selector itself is read either way, which
    ``test_selector_is_read_with_read_environ_false`` pins directly.
    """

    def test_load_picks_the_selector_environment_cascade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".env.dev").write_text("VALUE=dev-value\n")
        (tmp_path / ".env.prod").write_text("VALUE=prod-value\n")

        class Config(DotEnvConfig):
            env_selector_var = SELECTOR_VAR
            value: str = Field()

        monkeypatch.setenv(SELECTOR_VAR, "prod")
        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.value == "prod-value"
        assert config.loaded_with().env == "prod"

    def test_explicit_env_argument_beats_the_selector_at_load(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".env.dev").write_text("VALUE=dev-value\n")
        (tmp_path / ".env.prod").write_text("VALUE=prod-value\n")

        class Config(DotEnvConfig):
            env_selector_var = SELECTOR_VAR
            value: str = Field()

        monkeypatch.setenv(SELECTOR_VAR, "prod")
        config = Config.load(env="prod", env_dir=tmp_path, read_environ=False)

        assert config.value == "prod-value"
        assert Config.load(env="dev", env_dir=tmp_path, read_environ=False).value == "dev-value"

    def test_selector_name_is_absolute_despite_env_prefix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = SELECTOR_VAR
            value: str = Field(default="default")

        monkeypatch.setenv(SELECTOR_VAR, "prod")
        # A prefixed spelling of the selector name must be irrelevant: if the
        # prefix were prepended, this value would win and resolve "dev".
        monkeypatch.setenv(f"APP_{SELECTOR_VAR}", "dev")

        assert Config.load(read_dotfiles=False).loaded_with().env == "prod"

    def test_invalid_selector_value_is_rejected_at_load(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_selector_var = SELECTOR_VAR
            value: str = Field(default="default")

        monkeypatch.setenv(SELECTOR_VAR, "../etc")

        with pytest.raises(ValueError, match="Invalid environment name"):
            Config.load(read_dotfiles=False)

    def test_selector_is_read_with_read_environ_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The selector is load-control configuration, not a field value source."""
        (tmp_path / ".env.test").write_text("VALUE=from-env-file\n")

        class Config(DotEnvConfig):
            env_selector_var = SELECTOR_VAR
            value: str = Field(default="default")

        monkeypatch.setenv(SELECTOR_VAR, "test")
        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.value == "from-env-file"
        assert config.loaded_with().env == "test"

    def test_reload_keeps_the_recorded_environment_when_the_selector_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bare reload() repeats the recorded env instead of re-reading the selector."""
        (tmp_path / ".env.dev").write_text("VALUE=dev-value\n")
        (tmp_path / ".env.prod").write_text("VALUE=prod-value\n")

        class Config(DotEnvConfig):
            env_selector_var = SELECTOR_VAR
            value: str = Field()

        monkeypatch.setenv(SELECTOR_VAR, "dev")
        config = Config.load(env_dir=tmp_path, read_environ=False)
        assert config.value == "dev-value"

        monkeypatch.setenv(SELECTOR_VAR, "prod")
        config.reload()

        assert config.value == "dev-value"
        assert config.loaded_with().env == "dev"

    def test_reload_after_load_from_dict_consults_the_selector(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An instance with no recorded parameters resolves the selector afresh."""
        (tmp_path / ".env.prod").write_text("VALUE=prod-value\n")

        class Config(DotEnvConfig):
            env_selector_var = SELECTOR_VAR
            value: str = Field(default="default")

        config = Config.load_from_dict({"VALUE": "dict-value"})
        monkeypatch.setenv(SELECTOR_VAR, "prod")

        assert config.reload(env_dir=tmp_path, read_environ=False).value == "prod-value"
        assert config.loaded_with().env == "prod"


class TestSelectorClassSetting:
    """env_selector_var is a class-level setting, validated at class definition."""

    def test_not_discovered_as_a_field(self) -> None:
        class Config(DotEnvConfig):
            env_selector_var = SELECTOR_VAR
            value: str = Field(default="x")

        assert "env_selector_var" not in Config.get_fields()

    def test_inherited_by_subclass(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Base(DotEnvConfig):
            env_selector_var = SELECTOR_VAR
            value: str = Field(default="x")

        class Child(Base):
            pass

        monkeypatch.setenv(SELECTOR_VAR, "prod")

        assert Child.load(read_dotfiles=False).loaded_with().env == "prod"

    def test_explicit_none_disables_the_tier(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Config(DotEnvConfig):
            env_selector_var = None
            value: str = Field(default="x")

        monkeypatch.setenv(SELECTOR_VAR, "prod")
        monkeypatch.setenv("ENV", "staging")

        assert Config.load(read_dotfiles=False).loaded_with().env == "staging"

    def test_non_string_setting_rejected_at_class_definition(self) -> None:
        with pytest.raises(TypeError, match="env_selector_var"):

            class Config(DotEnvConfig):
                # Deliberately invalid value: exercises the class-definition guard.
                env_selector_var: int = 123  # pyright: ignore[reportIncompatibleVariableOverride]  # ty: ignore[incompatible-attribute-override]
                value: str = Field(default="x")

    def test_empty_string_setting_rejected_at_class_definition(self) -> None:
        with pytest.raises(TypeError, match="env_selector_var"):

            class Config(DotEnvConfig):
                env_selector_var = ""
                value: str = Field(default="x")

    def test_invalid_setting_from_a_plain_mixin_is_rejected(self) -> None:
        """A reused mixin must not bypass the selector's declaration guard."""

        class InvalidSelector:
            env_selector_var = ""

        with pytest.raises(TypeError, match="env_selector_var"):

            class Config(InvalidSelector, DotEnvConfig):
                value: str = Field(default="x")
