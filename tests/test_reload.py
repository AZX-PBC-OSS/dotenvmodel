"""Tests for config reload functionality."""

import gc
import json
import math
import pickle
from pathlib import Path
from typing import Any, cast

import pytest

from dotenvmodel import (
    ConstraintViolationError,
    DotEnvConfig,
    Field,
    LoadParams,
    MissingFieldError,
    TypeCoercionError,
    UnknownFieldError,
    ValidationError,
    ValidatorContext,
    field_validator,
)
from dotenvmodel.types import PostgresDsn, SecretStr
from tests.conftest import assert_secret_absent_from_chain


class ReloadSection(DotEnvConfig):
    """Nested section for the override-replay behaviour."""

    env_prefix = "RLD_SECTION_"
    host: str = Field(default="localhost")
    port: int = Field(default=10)


class ReloadRoot(DotEnvConfig):
    """Module-level, picklable root for the recorded-overrides contract."""

    env_prefix = "RLD_"
    name: str = Field(default="root")
    debug: bool = Field(default=False)
    tags: list[str] = Field(default_factory=list)
    section: ReloadSection = Field(default_factory=ReloadSection)


class ReloadDeepLeaf(DotEnvConfig):
    """Module-level leaf section for two-level nested override replay tests."""

    env_prefix = "RLD_DEEP_LEAF_"
    port: int = Field(default=10)
    host: str = Field(default="localhost")


class ReloadDeepMiddle(DotEnvConfig):
    """Module-level middle section for two-level nested override replay tests."""

    env_prefix = "RLD_DEEP_MID_"
    label: str = Field(default="mid")
    leaf: ReloadDeepLeaf = Field(default_factory=ReloadDeepLeaf)


class ReloadDeepRoot(DotEnvConfig):
    """Module-level root for two-level nested override replay and pickle tests."""

    env_prefix = "RLD_DEEP_ROOT_"
    name: str = Field(default="root")
    middle: ReloadDeepMiddle = Field(default_factory=ReloadDeepMiddle)


class ReloadSensitiveCreds(DotEnvConfig):
    """Module-level child for the inherited-sensitivity pickle contract."""

    env_prefix = "RLD_PICKLE_CREDS_"
    token: str = Field(default="pickle-secret")


class ReloadSensitiveRoot(DotEnvConfig):
    """Module-level sensitive mount for pickle round trips."""

    env_prefix = "RLD_PICKLE_"
    creds: ReloadSensitiveCreds = Field(default_factory=ReloadSensitiveCreds, sensitive=True)


class TestReload:
    """Test configuration reload functionality."""

    def test_reload_basic(self, monkeypatch) -> None:
        """Test basic reload functionality."""

        class Config(DotEnvConfig):
            host: str = Field()
            port: int = Field(default=8000)

        # Initial load
        monkeypatch.setenv("HOST", "localhost")
        monkeypatch.setenv("PORT", "3000")

        config = Config.load()
        assert config.host == "localhost"
        assert config.port == 3000

        # Change environment variables
        monkeypatch.setenv("HOST", "example.com")
        monkeypatch.setenv("PORT", "9000")

        # Reload
        config.reload()
        assert config.host == "example.com"
        assert config.port == 9000

    def test_reload_returns_self(self, monkeypatch) -> None:
        """Test that reload returns the same instance."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "initial")
        config = Config.load()

        monkeypatch.setenv("VALUE", "updated")
        result = config.reload()

        assert result is config
        assert config.value == "updated"

    def test_reload_with_prefix(self, monkeypatch) -> None:
        """Test reload with env_prefix."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            host: str = Field()
            port: int = Field()

        monkeypatch.setenv("APP_HOST", "localhost")
        monkeypatch.setenv("APP_PORT", "8000")

        config = Config.load()
        assert config.host == "localhost"
        assert config.port == 8000

        monkeypatch.setenv("APP_HOST", "example.com")
        monkeypatch.setenv("APP_PORT", "9000")

        config.reload()
        assert config.host == "example.com"
        assert config.port == 9000

    def test_reload_with_defaults(self, monkeypatch) -> None:
        """Test reload with default values."""

        class Config(DotEnvConfig):
            host: str = Field()
            port: int = Field(default=8000)
            debug: bool = Field(default=False)

        # Clean up any existing PORT and DEBUG env vars from other tests
        monkeypatch.delenv("PORT", raising=False)
        monkeypatch.delenv("DEBUG", raising=False)

        monkeypatch.setenv("HOST", "localhost")
        config = Config.load()
        assert config.host == "localhost"
        assert config.port == 8000
        assert config.debug is False

        # Set a value that was using default
        monkeypatch.setenv("PORT", "3000")
        monkeypatch.setenv("DEBUG", "true")

        config.reload()
        assert config.host == "localhost"
        assert config.port == 3000
        assert config.debug is True

    def test_reload_back_to_defaults(self, monkeypatch) -> None:
        """Test reload falls back to defaults when env var is removed."""

        class Config(DotEnvConfig):
            host: str = Field()
            port: int = Field(default=8000)

        monkeypatch.setenv("HOST", "localhost")
        monkeypatch.setenv("PORT", "3000")

        config = Config.load()
        assert config.port == 3000

        # Remove PORT env var
        monkeypatch.delenv("PORT")

        config.reload()
        assert config.port == 8000  # Back to default

    def test_reload_required_field_missing_fails(self, monkeypatch) -> None:
        """Test reload fails when required field becomes missing."""

        class Config(DotEnvConfig):
            host: str = Field()
            port: int = Field()

        monkeypatch.setenv("HOST", "localhost")
        monkeypatch.setenv("PORT", "8000")

        config = Config.load()
        assert config.host == "localhost"
        assert config.port == 8000

        # Remove required field
        monkeypatch.delenv("PORT")

        with pytest.raises(MissingFieldError) as exc_info:
            config.reload()

        assert "port" in str(exc_info.value).lower()

    def test_reload_with_validation(self, monkeypatch) -> None:
        """Test reload with field validation."""

        class Config(DotEnvConfig):
            port: int = Field(ge=1, le=65535)

        monkeypatch.setenv("PORT", "8000")
        config = Config.load()
        assert config.port == 8000

        # Set valid value
        monkeypatch.setenv("PORT", "9000")
        config.reload()
        assert config.port == 9000

        # Set invalid value
        monkeypatch.setenv("PORT", "99999")
        with pytest.raises(ConstraintViolationError):
            config.reload()

    def test_reload_with_type_coercion(self, monkeypatch) -> None:
        """Test reload with type coercion."""

        class Config(DotEnvConfig):
            port: int = Field()
            debug: bool = Field()
            hosts: list[str] = Field()

        monkeypatch.setenv("PORT", "8000")
        monkeypatch.setenv("DEBUG", "false")
        monkeypatch.setenv("HOSTS", "localhost,example.com")

        config = Config.load()
        assert config.port == 8000
        assert config.debug is False
        assert config.hosts == ["localhost", "example.com"]

        monkeypatch.setenv("PORT", "3000")
        monkeypatch.setenv("DEBUG", "true")
        monkeypatch.setenv("HOSTS", "api.example.com")

        config.reload()
        assert config.port == 3000
        assert config.debug is True
        assert config.hosts == ["api.example.com"]

    def test_reload_preserves_instance(self, monkeypatch) -> None:
        """Test that reload preserves instance identity."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "original")
        config = Config.load()
        original_id = id(config)

        monkeypatch.setenv("VALUE", "updated")
        config.reload()

        # Same instance
        assert id(config) == original_id
        assert config.value == "updated"

    def test_reload_with_alias(self, monkeypatch) -> None:
        """Test reload with field aliases."""

        class Config(DotEnvConfig):
            db_url: str = Field(alias="DATABASE_URL")

        monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/db1")
        config = Config.load()
        assert config.db_url == "postgresql://localhost/db1"

        monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/db2")
        config.reload()
        assert config.db_url == "postgresql://localhost/db2"

    def test_reload_multiple_times(self, monkeypatch) -> None:
        """Test reloading multiple times."""

        class Config(DotEnvConfig):
            counter: int = Field()

        monkeypatch.setenv("COUNTER", "1")
        config = Config.load()
        assert config.counter == 1

        monkeypatch.setenv("COUNTER", "2")
        config.reload()
        assert config.counter == 2

        monkeypatch.setenv("COUNTER", "3")
        config.reload()
        assert config.counter == 3

        monkeypatch.setenv("COUNTER", "4")
        config.reload()
        assert config.counter == 4

    def test_reload_with_complex_types(self, monkeypatch) -> None:
        """Test reload with complex types."""
        from uuid import UUID

        class Config(DotEnvConfig):
            tenant_id: UUID = Field()

        monkeypatch.setenv("TENANT_ID", "550e8400-e29b-41d4-a716-446655440000")
        config = Config.load()
        assert str(config.tenant_id) == "550e8400-e29b-41d4-a716-446655440000"

        monkeypatch.setenv("TENANT_ID", "6ba7b810-9dad-11d1-80b4-00c04fd430c8")
        config.reload()
        assert str(config.tenant_id) == "6ba7b810-9dad-11d1-80b4-00c04fd430c8"

    def test_reload_different_env(self, tmp_path, monkeypatch) -> None:
        """Test reload with different environment."""

        # Create .env files
        env_dir = tmp_path / "envs"
        env_dir.mkdir()

        (env_dir / ".env.dev").write_text("HOST=dev.example.com\nPORT=8000")
        (env_dir / ".env.prod").write_text("HOST=prod.example.com\nPORT=443")

        class Config(DotEnvConfig):
            host: str = Field()
            port: int = Field()

        config = Config.load(env="dev", env_dir=env_dir)
        assert config.host == "dev.example.com"
        assert config.port == 8000

        # Reload with different environment
        config.reload(env="prod", env_dir=env_dir)
        assert config.host == "prod.example.com"
        assert config.port == 443

    def test_reload_reuses_original_env(self, tmp_path) -> None:
        """Test that reload reuses original env parameter by default."""

        # Create .env files
        env_dir = tmp_path / "envs"
        env_dir.mkdir()

        (env_dir / ".env.dev").write_text("VALUE=dev_value")
        (env_dir / ".env.prod").write_text("VALUE=prod_value")

        class Config(DotEnvConfig):
            value: str = Field()

        # Load with env="dev"
        config = Config.load(env="dev", env_dir=env_dir)
        assert config.value == "dev_value"

        # Modify the .env.dev file
        (env_dir / ".env.dev").write_text("VALUE=dev_value_updated")

        # Reload without specifying env - should reuse "dev"
        config.reload()
        assert config.value == "dev_value_updated"

    def test_reload_reuses_original_override(self, tmp_path, monkeypatch) -> None:
        """Test that reload reuses original override parameter by default.

        Loaded with override=True (dotfiles beat the env var). A bare
        reload() must keep that recorded precedence instead of reverting
        to the override=False default — otherwise the value would flip to
        the env var's.
        """

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "env_value")
        (tmp_path / ".env").write_text("VALUE=file_value\n")

        # Load with override=True (dotfiles beat env vars)
        config = Config.load(env_dir=tmp_path, override=True)
        assert config.value == "file_value"

        # Change env var
        monkeypatch.setenv("VALUE", "new_env_value")

        # Reload should still use override=True
        config.reload()
        assert config.value == "file_value"

    def test_reload_stores_parameters(self, monkeypatch) -> None:
        """Test that load parameters are stored correctly."""

        class Config(DotEnvConfig):
            value: str = Field()

        monkeypatch.setenv("VALUE", "test")
        config = Config.load(env="prod", override=False)

        # Check stored parameters (resolved values, via loaded_with())
        params = config.loaded_with()
        assert params.env == "prod"
        assert params.override is False
        assert params.env_dir == Path.cwd()
        assert params.read_dotfiles is True
        assert params.load_local is True
        assert params.read_environ is True

    def test_reload_keeps_inherited_section_policies(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A nested section re-resolves the parent's policies on every load."""

        class Inner(DotEnvConfig):
            env_prefix = "INNER_"
            name: str = Field()

        class Outer(DotEnvConfig):
            strip_strings = True
            inner: Inner = Field()

        monkeypatch.setenv("INNER_NAME", "  first  ")
        config = Outer.load(env_dir=tmp_path)
        assert config.inner.name == "first"

        monkeypatch.setenv("INNER_NAME", "  second  ")
        monkeypatch.setattr(Outer, "strip_strings", False)
        assert config.reload().inner.name == "  second  "

    def test_nested_section_reload_preserves_inherited_policies(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reloading a nested section directly keeps the policies inherited from its parent."""

        class Section(DotEnvConfig):
            env_prefix = "NEST_SEC_"
            name: str = Field()
            token: SecretStr = Field()
            template: str = Field(default="${NEST_BASE}/v1")

        class Root(DotEnvConfig):
            env_prefix = "NEST_"
            strip_strings = True
            url_unquote_secrets = False
            interpolate_values = False
            section: Section = Field(default_factory=Section)

        monkeypatch.setenv("NEST_BASE", "resolved")
        monkeypatch.setenv("NEST_SEC_NAME", "  padded  ")
        monkeypatch.setenv("NEST_SEC_TOKEN", "a%2Fb")

        config = Root.load(env_dir=tmp_path, read_dotfiles=False)
        assert config.section.name == "padded"
        assert config.section.token.get_secret_value() == "a%2Fb"
        assert config.section.template == "${NEST_BASE}/v1"

        # First and repeated nested reloads keep all three inherited policies.
        monkeypatch.setenv("NEST_SEC_NAME", "  again  ")
        monkeypatch.setenv("NEST_SEC_TOKEN", "c%2Fd")
        config.section.reload(env_dir=tmp_path, read_dotfiles=False)
        assert config.section.name == "again"
        assert config.section.token.get_secret_value() == "c%2Fd"
        assert config.section.template == "${NEST_BASE}/v1"

        monkeypatch.setenv("NEST_SEC_NAME", "  third  ")
        config.section.reload(env_dir=tmp_path, read_dotfiles=False)
        assert config.section.name == "third"
        assert config.section.token.get_secret_value() == "c%2Fd"
        assert config.section.template == "${NEST_BASE}/v1"

    def test_three_level_nested_section_reload_preserves_inherited_policies(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both middle and leaf sections keep inherited policies across direct reload()."""

        class Leaf(DotEnvConfig):
            env_prefix = "LEAF_"
            name: str = Field()
            token: SecretStr = Field()

        class Middle(DotEnvConfig):
            env_prefix = "MID_"
            url_unquote_secrets = False
            leaf: Leaf = Field(default_factory=Leaf)

        class Root(DotEnvConfig):
            env_prefix = "ROOT_"
            strip_strings = True
            middle: Middle = Field(default_factory=Middle)

        monkeypatch.setenv("LEAF_NAME", "  one  ")
        monkeypatch.setenv("LEAF_TOKEN", "a%2Fb")

        config = Root.load(env_dir=tmp_path, read_dotfiles=False)
        assert config.middle.leaf.name == "one"
        assert config.middle.leaf.token.get_secret_value() == "a%2Fb"

        # Reloading the leaf directly preserves both root's strip and middle's url_unquote.
        monkeypatch.setenv("LEAF_NAME", "  two  ")
        monkeypatch.setenv("LEAF_TOKEN", "x%2Fy")
        config.middle.leaf.reload(env_dir=tmp_path, read_dotfiles=False)
        assert config.middle.leaf.name == "two"
        assert config.middle.leaf.token.get_secret_value() == "x%2Fy"

        # Reloading the middle propagates its inherited root strip policy down to the new leaf.
        monkeypatch.setenv("LEAF_NAME", "  three  ")
        config.middle.reload(env_dir=tmp_path, read_dotfiles=False)
        assert config.middle.leaf.name == "three"
        assert config.middle.leaf.token.get_secret_value() == "x%2Fy"

    def test_failed_nested_section_reload_preserves_values_and_inherited_policies(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failed nested reload rolls back values and keeps inherited policies for later reloads."""

        class Section(DotEnvConfig):
            env_prefix = "FAIL_SEC_"
            name: str = Field()
            port: int = Field()

        class Root(DotEnvConfig):
            strip_strings = True
            section: Section = Field(default_factory=Section)

        monkeypatch.setenv("FAIL_SEC_NAME", "  initial  ")
        monkeypatch.setenv("FAIL_SEC_PORT", "8080")
        config = Root.load(env_dir=tmp_path, read_dotfiles=False)
        assert config.section.name == "initial"
        assert config.section.port == 8080

        monkeypatch.setenv("FAIL_SEC_NAME", "  broken  ")
        monkeypatch.setenv("FAIL_SEC_PORT", "not-an-int")
        with pytest.raises(TypeCoercionError):
            config.section.reload(env_dir=tmp_path, read_dotfiles=False)

        assert config.section.name == "initial"
        assert config.section.port == 8080

        monkeypatch.setenv("FAIL_SEC_NAME", "  recovered  ")
        monkeypatch.setenv("FAIL_SEC_PORT", "9090")
        config.section.reload(env_dir=tmp_path, read_dotfiles=False)
        assert config.section.name == "recovered"
        assert config.section.port == 9090

    def test_direct_nested_reload_observes_ancestor_policy_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Direct nested reload() re-resolves live ancestor policies, matching root reload()."""

        class Leaf(DotEnvConfig):
            env_prefix = "LIVE_LEAF_"
            name: str = Field()

        class Middle(DotEnvConfig):
            env_prefix = "LIVE_MID_"
            leaf: Leaf = Field(default_factory=Leaf)

        class Root(DotEnvConfig):
            env_prefix = "LIVE_ROOT_"
            strip_strings = True
            middle: Middle = Field(default_factory=Middle)

        monkeypatch.setenv("LIVE_LEAF_NAME", "  padded  ")
        config = Root.load(env_dir=tmp_path, read_dotfiles=False)
        assert config.middle.leaf.name == "padded"

        # Mutate the ancestor class setting and verify direct nested reload
        # matches root reload instead of replaying a stale policy snapshot.
        monkeypatch.setattr(Root, "strip_strings", False)
        config.middle.leaf.reload(env_dir=tmp_path, read_dotfiles=False)
        assert config.middle.leaf.name == "  padded  "

        config.reload(env_dir=tmp_path, read_dotfiles=False)
        assert config.middle.leaf.name == "  padded  "

        # Toggling back to True also propagates through a middle reload and a
        # subsequent direct leaf reload.
        monkeypatch.setattr(Root, "strip_strings", True)
        config.middle.reload(env_dir=tmp_path, read_dotfiles=False)
        assert config.middle.leaf.name == "padded"

        monkeypatch.setattr(Root, "strip_strings", False)
        config.middle.leaf.reload(env_dir=tmp_path, read_dotfiles=False)
        assert config.middle.leaf.name == "  padded  "


class TestReloadProvenance:
    """reload() commits load state and provenance atomically with the values."""

    def test_successful_reload_replaces_provenance(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "RELOAD_PROV_"
            host: str = Field(default="localhost")
            port: int = Field(default=8000)

        monkeypatch.setenv("RELOAD_PROV_PORT", "9000")
        config = Config.load(read_dotfiles=False)
        assert dict(config.field_sources) == {"host": "default", "port": "environ"}
        assert config.fields_set == frozenset({"port"})

        monkeypatch.delenv("RELOAD_PROV_PORT")
        monkeypatch.setenv("RELOAD_PROV_HOST", "example.com")
        config.reload()

        assert (config.host, config.port) == ("example.com", 8000)
        assert dict(config.field_sources) == {"host": "environ", "port": "default"}
        assert config.fields_set == frozenset({"host"})

    def test_post_load_on_the_staging_clone_sees_the_staged_state(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "RELOAD_PROV_"
            value: str = Field(default="a")

            def post_load(self) -> None:
                self.seen_loaded = self.is_loaded
                self.seen_sources = dict(self.field_sources)
                self.seen_env_vars = dict(self.field_env_vars)
                self.seen_set = set(self.fields_set)

        config = Config.load(read_dotfiles=False)
        assert config.seen_sources == {"value": "default"}
        assert config.seen_env_vars == {"value": None}
        assert config.seen_set == set()

        monkeypatch.setenv("RELOAD_PROV_VALUE", "configured")
        config.reload()

        assert config.seen_loaded is True
        assert config.seen_sources == {"value": "environ"}
        assert config.seen_env_vars == {"value": "RELOAD_PROV_VALUE"}
        assert config.seen_set == {"value"}

    def test_successful_reload_replaces_the_winning_env_var_names(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "RELOAD_ALIAS_"
            token: str = Field(default="default", alias=("RELOAD_NEW_TOKEN", "RELOAD_OLD_TOKEN"))

        monkeypatch.delenv("RELOAD_NEW_TOKEN", raising=False)
        monkeypatch.setenv("RELOAD_OLD_TOKEN", "from-old")
        config = Config.load(read_dotfiles=False)
        assert dict(config.field_env_vars) == {"token": "RELOAD_OLD_TOKEN"}

        monkeypatch.delenv("RELOAD_OLD_TOKEN")
        monkeypatch.setenv("RELOAD_NEW_TOKEN", "from-new")
        config.reload()

        assert config.token == "from-new"
        assert dict(config.field_env_vars) == {"token": "RELOAD_NEW_TOKEN"}

    def test_failed_reload_leaves_the_winning_env_var_names_untouched(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "RELOAD_ALIAS_"
            token: str = Field(default="default", alias=("RELOAD_NEW_TOKEN", "RELOAD_OLD_TOKEN"))
            port: int = Field(default=8000, ge=1, le=65535)

        monkeypatch.delenv("RELOAD_NEW_TOKEN", raising=False)
        monkeypatch.setenv("RELOAD_OLD_TOKEN", "from-old")
        monkeypatch.setenv("RELOAD_ALIAS_PORT", "9000")
        config = Config.load(read_dotfiles=False)
        env_vars_before = dict(config.field_env_vars)
        assert env_vars_before == {
            "token": "RELOAD_OLD_TOKEN",
            "port": "RELOAD_ALIAS_PORT",
        }

        # The staged load would report a different alias and a rejected value;
        # the failure must leave the committed map exactly as it was.
        monkeypatch.delenv("RELOAD_OLD_TOKEN")
        monkeypatch.setenv("RELOAD_NEW_TOKEN", "from-new")
        monkeypatch.setenv("RELOAD_ALIAS_PORT", "99999")
        with pytest.raises(ConstraintViolationError):
            config.reload()

        assert dict(config.field_env_vars) == env_vars_before
        assert dict(config.field_sources) == {"token": "environ", "port": "environ"}

    def test_validation_failure_leaves_provenance_untouched(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "RELOAD_PROV_"
            host: str = Field(default="localhost")
            port: int = Field(default=8000, ge=1, le=65535)

        monkeypatch.setenv("RELOAD_PROV_HOST", "example.com")
        monkeypatch.setenv("RELOAD_PROV_PORT", "9000")
        config = Config.load(read_dotfiles=False)
        sources_before = dict(config.field_sources)
        fields_before = config.fields_set

        monkeypatch.setenv("RELOAD_PROV_PORT", "99999")
        with pytest.raises(ConstraintViolationError):
            config.reload()

        assert config.is_loaded is True
        assert dict(config.field_sources) == sources_before
        assert config.fields_set == fields_before

    def test_post_load_failure_leaves_provenance_untouched(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "RELOAD_PROV_"
            value: str = Field(default="good")

            def post_load(self) -> list[ValidationError] | None:
                if self.value == "bad":
                    return [ValidationError(field_name="value", value="bad", error_msg="rejected")]
                return None

        monkeypatch.setenv("RELOAD_PROV_VALUE", "changed")
        config = Config.load(read_dotfiles=False)
        sources_before = dict(config.field_sources)

        monkeypatch.setenv("RELOAD_PROV_VALUE", "bad")
        with pytest.raises(ValidationError, match="rejected"):
            config.reload()

        assert config.is_loaded is True
        assert dict(config.field_sources) == sources_before
        assert config.value == "changed"

    def test_failed_reload_on_bare_instance_leaves_it_unloaded(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "RELOAD_PROV_"
            host: str = Field()

        config = Config()

        with pytest.raises(MissingFieldError):
            config.reload(read_dotfiles=False)

        assert config.is_loaded is False
        assert dict(config.field_sources) == {}
        assert config.fields_set == frozenset()

    def test_successful_reload_on_bare_instance_marks_it_loaded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "RELOAD_BARE_"
            value: str = Field(default="default")

        config = Config()
        monkeypatch.setenv("RELOAD_BARE_VALUE", "configured")

        assert config.reload(read_dotfiles=False) is config
        assert config.is_loaded is True
        assert dict(config.field_sources) == {"value": "environ"}
        assert config.fields_set == frozenset({"value"})

    def test_root_hook_failure_preserves_nested_provenance_and_identity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Section(DotEnvConfig):
            value: str = Field(
                default="section-default",
                alias=("RELOAD_NESTED_NEW_VALUE", "RELOAD_NESTED_OLD_VALUE"),
            )

        class Config(DotEnvConfig):
            env_prefix = "RELOAD_ROOT_"
            value: str = Field(default="root-default")
            section: Section = Field(default_factory=Section)

            def post_load(self) -> list[ValidationError] | None:
                if self.value == "reject":
                    return [
                        ValidationError(field_name="value", value=self.value, error_msg="rejected")
                    ]
                return None

        monkeypatch.setenv("RELOAD_ROOT_VALUE", "initial-root")
        monkeypatch.delenv("RELOAD_NESTED_NEW_VALUE", raising=False)
        monkeypatch.setenv("RELOAD_NESTED_OLD_VALUE", "initial-section")
        config = Config.load(read_dotfiles=False)
        section_before = config.section
        root_sources_before = dict(config.field_sources)
        section_sources_before = dict(config.section.field_sources)
        section_env_vars_before = dict(config.section.field_env_vars)
        assert section_env_vars_before == {"value": "RELOAD_NESTED_OLD_VALUE"}

        monkeypatch.setenv("RELOAD_ROOT_VALUE", "reject")
        monkeypatch.delenv("RELOAD_NESTED_OLD_VALUE")
        monkeypatch.setenv("RELOAD_NESTED_NEW_VALUE", "changed-section")
        with pytest.raises(ValidationError, match="rejected"):
            config.reload()

        assert config.value == "initial-root"
        assert config.section is section_before
        assert config.section.value == "initial-section"
        assert dict(config.field_sources) == root_sources_before
        assert dict(config.section.field_sources) == section_sources_before
        assert dict(config.section.field_env_vars) == section_env_vars_before
        assert config.fields_set == frozenset({"value"})
        assert config.section.fields_set == frozenset({"value"})


class TestReloadLoadedWith:
    """post_load() reads the running reload's parameters, and a failed reload keeps the old ones."""

    def test_root_and_nested_hooks_see_the_reloads_new_parameters(self) -> None:
        seen: dict[str, list[LoadParams]] = {"root": [], "section": []}

        class Section(DotEnvConfig):
            value: str = Field(default="section")

            def post_load(self) -> None:
                seen["section"].append(self.loaded_with())

        class Config(DotEnvConfig):
            value: str = Field(default="root")
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                seen["root"].append(self.loaded_with())

        config = Config.load(env="dev", read_dotfiles=False)
        first = config.loaded_with()

        config.reload(env="prod", read_environ=False)

        current = config.loaded_with()
        assert seen["root"][0] is first
        assert seen["section"][0] is first
        assert seen["root"][1] is current
        assert seen["section"][1] is current
        assert config.section.loaded_with() is current
        assert current is not first
        assert current.env == "prod"
        assert current.read_environ is False

    def test_dict_loaded_instance_exposes_the_new_parameters_after_reload(self) -> None:
        seen: list[LoadParams | None] = []

        class Config(DotEnvConfig):
            value: str = Field(default="a")

            def post_load(self) -> None:
                try:
                    seen.append(self.loaded_with())
                except RuntimeError:
                    # A dict load records nothing, so the hook is written to
                    # work on both paths.
                    seen.append(None)

        config = Config.load_from_dict({"VALUE": "from-dict"})
        assert seen == [None]

        config.reload(env="prod", read_dotfiles=False)

        assert seen[1] is config.loaded_with()
        assert seen[1] is not None
        assert seen[1].env == "prod"

    def test_failed_field_validation_keeps_the_previous_load_parameters(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Section(DotEnvConfig):
            env_prefix = "RELOAD_PARAMS_SECTION_"
            port: int = Field(default=1, le=100)

        class Config(DotEnvConfig):
            env_prefix = "RELOAD_PARAMS_"
            value: str = Field(default="x")
            section: Section = Field(default_factory=Section)

        monkeypatch.setenv("RELOAD_PARAMS_SECTION_PORT", "20")
        config = Config.load(read_dotfiles=False)
        params_before = config.loaded_with()
        section_params_before = config.section.loaded_with()
        section_before = config.section

        monkeypatch.setenv("RELOAD_PARAMS_SECTION_PORT", "9999")
        with pytest.raises(ConstraintViolationError):
            config.reload()

        assert config.loaded_with() is params_before
        assert config.section is section_before
        assert config.section.loaded_with() is section_params_before

    def test_failed_root_hook_keeps_the_previous_load_parameters(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[LoadParams] = []

        class Section(DotEnvConfig):
            value: str = Field(default="section")

        class Config(DotEnvConfig):
            fail: bool = Field(default=False)
            section: Section = Field(default_factory=Section)

            def post_load(self) -> list[ValidationError] | None:
                seen.append(self.loaded_with())
                if self.fail:
                    return [ValidationError(field_name="fail", value=self.fail, error_msg="bad")]
                return None

        monkeypatch.delenv("FAIL", raising=False)
        config = Config.load(read_dotfiles=False)
        params_before = config.loaded_with()
        section_before = config.section
        section_params_before = config.section.loaded_with()

        monkeypatch.setenv("FAIL", "true")
        with pytest.raises(ValidationError, match="bad"):
            config.reload(env="prod")

        # The hook saw the new record, but the live tree kept the old one.
        assert len(seen) == 2
        assert seen[1].env == "prod"
        assert config.loaded_with() is params_before
        assert config.section is section_before
        assert config.section.loaded_with() is section_params_before

    def test_failed_nested_hook_keeps_the_previous_load_parameters(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Section(DotEnvConfig):
            env_prefix = "RELOAD_PARAMS_HOOK_SECTION_"
            fail: bool = Field(default=False)

            def post_load(self) -> list[ValidationError] | None:
                if self.fail:
                    return [ValidationError(field_name="fail", value=self.fail, error_msg="bad")]
                return None

        class Config(DotEnvConfig):
            env_prefix = "RELOAD_PARAMS_HOOK_ROOT_"
            section: Section = Field(default_factory=Section)

        monkeypatch.delenv("RELOAD_PARAMS_HOOK_SECTION_FAIL", raising=False)
        config = Config.load(read_dotfiles=False)
        params_before = config.loaded_with()
        section_params_before = config.section.loaded_with()

        monkeypatch.setenv("RELOAD_PARAMS_HOOK_SECTION_FAIL", "true")
        with pytest.raises(ValidationError, match="bad"):
            config.reload()

        assert config.loaded_with() is params_before
        assert config.section.loaded_with() is section_params_before

    def test_direct_nested_reload_replays_the_root_parameters(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Section(DotEnvConfig):
            env_prefix = "NESTED_RELOAD_"
            port: int = Field(default=1)

        class Config(DotEnvConfig):
            env_prefix = "NESTED_RELOAD_ROOT_"
            section: Section = Field(default_factory=Section)

        env_dir = tmp_path / "envfiles"
        env_dir.mkdir()
        dotfile = env_dir / ".env.prod"
        dotfile.write_text("NESTED_RELOAD_PORT=21\n")
        monkeypatch.delenv("NESTED_RELOAD_PORT", raising=False)

        config = Config.load(env="prod", env_dir=env_dir, read_environ=False)
        assert config.section.port == 21
        params_before = config.loaded_with()
        assert config.section.loaded_with() is params_before

        # A changed cwd and DOTENV_DIR must not pull the nested reload back to
        # the ambient tiers: it replays the root's resolved parameters.
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        monkeypatch.setenv("DOTENV_DIR", str(elsewhere))
        dotfile.write_text("NESTED_RELOAD_PORT=22\n")

        config.section.reload()

        assert config.section.port == 22
        assert config.section.loaded_with() == params_before


class TestReloadAtomicity:
    """A failed reload() discards the staged state; a successful one commits it."""

    def test_coercion_failure_leaves_instance_untouched(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            hosts: list[str] = Field()
            port: int = Field()
            label: str = Field(default="app")

        monkeypatch.delenv("HOSTS", raising=False)
        monkeypatch.delenv("LABEL", raising=False)
        monkeypatch.setenv("HOSTS", "a,b")
        monkeypatch.setenv("PORT", "8000")
        config = Config.load()
        before = dict(vars(config))
        params_before = config.loaded_with()

        monkeypatch.setenv("HOSTS", "c,d")
        monkeypatch.setenv("PORT", "not-an-int")
        monkeypatch.setenv("LABEL", "changed")
        with pytest.raises(TypeCoercionError):
            config.reload()

        assert vars(config) == before
        assert config.loaded_with() is params_before
        assert (config.hosts, config.port, config.label) == (["a", "b"], 8000, "app")

    def test_constraint_failure_leaves_instance_untouched(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            port: int = Field(default=8080, ge=1, le=65535)

        monkeypatch.setenv("PORT", "9000")
        config = Config.load()
        before = dict(vars(config))

        monkeypatch.setenv("PORT", "99999")
        with pytest.raises(ConstraintViolationError):
            config.reload()

        assert vars(config) == before
        assert config.port == 9000

    def test_field_validator_failure_leaves_instance_untouched(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            region: str = Field(default="eu")

            @field_validator("region")
            def accept_eu_only(self, value: str, ctx: ValidatorContext) -> str:
                if value != "eu":
                    raise ValueError("unsupported region")
                return value

        monkeypatch.setenv("REGION", "eu")
        config = Config.load()
        before = dict(vars(config))

        monkeypatch.setenv("REGION", "us")
        with pytest.raises(ConstraintViolationError):
            config.reload()

        assert vars(config) == before
        assert config.region == "eu"

    def test_successful_reload_commits_a_hook_attribute_deletion(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            worker_name: str = Field(default="x")
            derived: str | None = Field(default=None)
            drop_derived: bool = Field(default=False)

            def post_load(self) -> list[ValidationError] | None:
                if self.drop_derived:
                    del self.derived
                else:
                    self.derived = f"derived:{self.worker_name}"
                return None

        monkeypatch.delenv("DROP_DERIVED", raising=False)
        config = Config.load()
        assert config.derived == "derived:x"

        monkeypatch.setenv("WORKER_NAME", "y")
        monkeypatch.setenv("DROP_DERIVED", "true")
        config.reload()

        assert config.worker_name == "y"
        # The deletion is committed: the field falls back to its class default.
        assert config.derived is None
        assert "derived" not in vars(config)

    def test_successful_reload_commits_slot_updates_and_deletions(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            __slots__ = ("_scratch",)
            _scratch: str
            value: str = Field(default="a")
            drop_scratch: bool = Field(default=False)

            def post_load(self) -> list[ValidationError] | None:
                if self.drop_scratch:
                    del self._scratch
                else:
                    self._scratch = f"scratch:{self.value}"
                return None

        monkeypatch.delenv("DROP_SCRATCH", raising=False)
        config = Config.load()
        assert config._scratch == "scratch:a"

        monkeypatch.setenv("VALUE", "b")
        config.reload()
        assert config._scratch == "scratch:b"

        monkeypatch.setenv("DROP_SCRATCH", "true")
        config.reload()
        assert not hasattr(config, "_scratch")

    def test_failed_reload_preserves_slot_bindings(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            __slots__ = ("_added", "_changed", "_removed")
            _changed: str
            _removed: str
            _added: str
            value: str = Field(default="a")
            fail: bool = Field(default=False)

            def __init__(self) -> None:
                self._changed = "original"
                self._removed = "keep"

            def post_load(self) -> list[ValidationError] | None:
                if self.fail:
                    self._changed = "staged"
                    del self._removed
                    self._added = "staged"
                    return [ValidationError(field_name="fail", value=True, error_msg="bad")]
                return None

        monkeypatch.delenv("VALUE", raising=False)
        monkeypatch.delenv("FAIL", raising=False)
        config = Config.load(read_dotfiles=False)

        monkeypatch.setenv("VALUE", "b")
        monkeypatch.setenv("FAIL", "true")
        with pytest.raises(ValidationError, match="bad"):
            config.reload()

        assert config.value == "a"
        assert config._changed == "original"
        assert config._removed == "keep"
        assert not hasattr(config, "_added")

    def test_reload_preserves_slots_declared_with_an_iterator(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            __slots__ = iter(("_state",))
            _state: str
            value: str = Field(default="a")
            seen: str | None = Field(default=None)

            def __init__(self) -> None:
                self._state = "kept"

            def post_load(self) -> list[ValidationError] | None:
                self.seen = self._state
                return None

        config = Config.load(read_dotfiles=False)
        monkeypatch.setenv("VALUE", "b")

        assert config.reload() is config
        assert config.value == "b"
        assert config.seen == "kept"

    def test_reload_preserves_inherited_and_private_slot_values(self, monkeypatch) -> None:
        class Base(DotEnvConfig):
            __slots__ = ("_inherited_slot",)
            _inherited_slot: str
            value: str = Field(default="a")

        class Config(Base):
            __slots__ = ("__private_slot",)
            __private_slot: str
            seen: str | None = Field(default=None)

            def __init__(self) -> None:
                self._inherited_slot = "inherited-value"
                self.__private_slot = "private-value"

            def post_load(self) -> list[ValidationError] | None:
                self.seen = f"{self._inherited_slot}|{self.__private_slot}"
                return None

        config = Config.load()
        assert config.seen == "inherited-value|private-value"

        monkeypatch.setenv("VALUE", "b")
        config.reload()

        assert config.value == "b"
        assert config.seen == "inherited-value|private-value"

    def test_reload_preserves_a_single_string_slot(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            __slots__ = "_state"
            _state: str
            value: str = Field(default="a")
            seen: str | None = Field(default=None)

            def __init__(self) -> None:
                self._state = "kept"

            def post_load(self) -> list[ValidationError] | None:
                self.seen = self._state
                return None

        config = Config.load()
        assert config.seen == "kept"

        monkeypatch.setenv("VALUE", "b")
        config.reload()

        assert config.value == "b"
        assert config.seen == "kept"

    def test_reload_tolerates_a_declared_but_unset_slot(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            __slots__ = ("_spare",)
            _spare: str | None
            value: str = Field(default="a")

        config = Config.load()
        assert not hasattr(config, "_spare")

        monkeypatch.setenv("VALUE", "b")
        config.reload()

        assert config.value == "b"
        assert not hasattr(config, "_spare")

    def test_reload_ignores_slots_for_dict_and_weakref_storage(self, monkeypatch) -> None:
        class StorageSlotsMixin:
            __slots__ = ("__dict__", "__weakref__")

        class Config(StorageSlotsMixin, DotEnvConfig):
            value: str = Field(default="a")

        config = Config.load()

        monkeypatch.setenv("VALUE", "b")
        assert config.reload() is config
        assert config.value == "b"

    def test_bare_instance_reload_ignores_required_init_and_custom_copy(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="a")
            seen: str | None = Field(default=None)

            def __init__(self, tenant: str) -> None:
                self.tenant = tenant

            def __copy__(self) -> "Config":
                raise AssertionError("reload() must not copy through __copy__")

            def post_load(self) -> list[ValidationError] | None:
                self.seen = self.tenant
                return None

        monkeypatch.setenv("VALUE", "b")
        config = Config("acme")
        with pytest.raises(RuntimeError):
            config.loaded_with()

        assert config.reload() is config

        assert config.value == "b"
        assert config.seen == "acme"
        assert config.tenant == "acme"
        assert config.loaded_with().read_dotfiles is True

    def test_failed_reload_of_bare_instance_leaves_it_unloaded(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            required_value: str = Field()

        monkeypatch.delenv("REQUIRED_VALUE", raising=False)
        config = Config()

        with pytest.raises(MissingFieldError):
            config.reload()

        assert vars(config) == {}
        with pytest.raises(RuntimeError):
            config.loaded_with()

    def test_dict_loaded_instance_reload_is_atomic(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="a")
            port: int = Field(default=1)

        config = Config.load_from_dict({"VALUE": "dict-value", "PORT": "2"})

        monkeypatch.setenv("VALUE", "env-value")
        monkeypatch.setenv("PORT", "3")
        assert config.reload() is config
        assert (config.value, config.port) == ("env-value", 3)

        before = dict(vars(config))
        monkeypatch.setenv("VALUE", "next-value")
        monkeypatch.setenv("PORT", "not-an-int")
        with pytest.raises(TypeCoercionError):
            config.reload()

        assert vars(config) == before
        assert (config.value, config.port) == ("env-value", 3)

    def test_reload_clears_staging_dict_attributes_before_finalizer_runs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class Config(DotEnvConfig):
            port: int = Field(default=8000)

            def __init__(self) -> None:
                self._resource: Resource | None = None

            def __del__(self) -> None:
                resource = getattr(self, "_resource", None)
                if resource is not None:
                    resource.close()

        config = Config.load()
        resource = Resource()
        config._resource = resource

        monkeypatch.setenv("PORT", "9000")
        assert config.reload() is config
        gc.collect()
        assert config.port == 9000
        assert resource.closed is False

        monkeypatch.setenv("PORT", "not-an-int")
        with pytest.raises(TypeCoercionError):
            config.reload()
        gc.collect()
        assert config.port == 9000
        assert resource.closed is False

        del config
        gc.collect()
        assert resource.closed is True

    def test_reload_clears_staging_slot_attributes_before_finalizer_runs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class Config(DotEnvConfig):
            __slots__ = ("_resource",)
            port: int = Field(default=8000)
            _resource: Resource | None

            def __del__(self) -> None:
                resource = getattr(self, "_resource", None)
                if resource is not None:
                    resource.close()

        config = Config.load()
        resource = Resource()
        config._resource = resource

        monkeypatch.setenv("PORT", "9000")
        assert config.reload() is config
        gc.collect()
        assert config.port == 9000
        assert resource.closed is False

        monkeypatch.setenv("PORT", "not-an-int")
        with pytest.raises(TypeCoercionError):
            config.reload()
        gc.collect()
        assert config.port == 9000
        assert resource.closed is False

        del config
        gc.collect()
        assert resource.closed is True


class TestReloadSensitiveCollectionAtomicity:
    """A failed reload() of a secret-holding collection redacts the whole
    error chain and preserves every prior binding; a valid one commits."""

    def test_failed_reload_of_dsn_map_redacts_and_preserves_state(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            replicas: dict[str, PostgresDsn] = Field()

            @field_validator("replicas")
            def reject_loopback(
                self, value: dict[str, PostgresDsn], ctx: ValidatorContext
            ) -> dict[str, PostgresDsn]:
                for name, dsn in value.items():
                    if "127.0.0.1" in dsn:
                        # Deliberately leak the password into the hook error;
                        # the raised violation must not carry it onward.
                        raise ValueError(f"replica {name} must not be loopback: {dsn}")
                return value

        monkeypatch.setenv("REPLICAS", "primary=postgresql://db:pw-one@prod.example.com/app")
        config = Config.load()
        assert config.replicas == {"primary": "postgresql://db:pw-one@prod.example.com/app"}
        before = dict(vars(config))
        params_before = config.loaded_with()

        monkeypatch.setenv("REPLICAS", "primary=postgresql://db:pw-two@127.0.0.1/app")
        with pytest.raises(ConstraintViolationError) as exc_info:
            config.reload()

        assert_secret_absent_from_chain(exc_info.value, "pw-two")
        assert exc_info.value.value == "**********"
        assert vars(config) == before
        assert config.loaded_with() is params_before
        assert config.replicas["primary"] == "postgresql://db:pw-one@prod.example.com/app"

        monkeypatch.setenv("REPLICAS", "primary=postgresql://db:pw-three@standby.example.com/app")
        assert config.reload() is config
        assert config.replicas == {"primary": "postgresql://db:pw-three@standby.example.com/app"}


class TestReloadOverrides:
    """`reload(overrides=...)` retention, replacement, clearing, and rollback."""

    def test_bare_reload_replays_the_recorded_overrides(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RLD_NAME", "from-env")
        config = ReloadRoot.load(read_dotfiles=False, overrides={"name": "from-override"})

        monkeypatch.setenv("RLD_NAME", "changed-env")
        config.reload()

        assert config.name == "from-override"
        assert config.field_sources["name"] == "override"

    def test_bare_reload_still_refreshes_non_overridden_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = ReloadRoot.load(read_dotfiles=False, overrides={"name": "from-override"})

        monkeypatch.setenv("RLD_DEBUG", "true")
        config.reload()

        assert config.debug is True
        assert config.field_sources["debug"] == "environ"
        assert config.name == "from-override"

    def test_bare_reload_replays_a_partial_nested_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RLD_SECTION_HOST", "env-host")
        config = ReloadRoot.load(read_dotfiles=False, overrides={"section": {"port": 9000}})

        config.reload()

        assert config.section.port == 9000
        assert config.section.host == "env-host"
        assert dict(config.section.field_sources) == {"host": "environ", "port": "override"}

    def test_bare_reload_replays_a_typed_override_through_the_hooks(self) -> None:
        class Hooked(DotEnvConfig):
            env_prefix = "RLD_HOOK_"
            number: int = Field(default=1)

            @field_validator("number", mode="before")
            def reject_non_strings(self, value: str, ctx: ValidatorContext) -> str:
                return value.strip()

            @field_validator("number")
            def double(self, value: int, ctx: ValidatorContext) -> int:
                return value * 2

        config = Hooked.load(read_dotfiles=False, overrides={"number": 7})
        assert config.number == 14

        config.reload()

        # The raw override is replayed, not the post-hook value doubled again.
        assert config.number == 14

    def test_empty_overrides_clear_the_record_and_restore_pickling(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("RLD_NAME", "from-env")
        config = ReloadRoot.load(read_dotfiles=False, overrides={"name": "from-override"})
        with pytest.raises(TypeError, match="recorded overrides"):
            pickle.dumps(config)

        config.reload(overrides={})

        assert config.name == "from-env"
        assert config.field_sources["name"] == "environ"
        restored = pickle.loads(pickle.dumps(config))
        assert restored.name == "from-env"

    def test_new_overrides_replace_the_record_atomically(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("RLD_NAME=from-file\n")
        config = ReloadRoot.load(env_dir=tmp_path, overrides={"name": "first"})

        config.reload(overrides={"section": {"port": 9000}})

        assert config.name == "from-file"
        assert config.section.port == 9000
        assert config.section.host == "localhost"
        config.reload()
        assert config.name == "from-file"
        assert config.section.port == 9000

    def test_failed_reload_keeps_values_provenance_and_record(self) -> None:
        class Strict(DotEnvConfig):
            env_prefix = "RLD_STRICT_"
            port: int = Field(default=1, ge=1, le=100)

        config = Strict.load(read_dotfiles=False, overrides={"port": 50})
        loaded_with = config.loaded_with()

        with pytest.raises(ConstraintViolationError):
            config.reload(overrides={"port": 500})

        assert config.port == 50
        assert config.field_sources["port"] == "override"
        assert config.loaded_with() == loaded_with
        config.reload()
        assert config.port == 50

    def test_failed_adoption_of_a_new_tree_keeps_the_previous_record(self) -> None:
        config = ReloadRoot.load(read_dotfiles=False, overrides={"name": "first"})

        with pytest.raises(TypeCoercionError):
            config.reload(overrides={"section": {"port": "not-a-number"}})

        assert config.name == "first"
        assert config.section.port == 10
        config.reload()
        assert config.name == "first"

    def test_invalid_override_tree_fails_before_reading_dotfiles(self, tmp_path: Path) -> None:
        config = ReloadRoot.load(env_dir=tmp_path, overrides={"name": "first"})

        with pytest.raises(ValueError, match="unknown override field 'unknown'"):
            config.reload(env_dir=tmp_path / "missing", overrides={"unknown": 1})

        assert config.is_loaded is True
        assert config.name == "first"
        config.reload()
        assert config.name == "first"
        assert config.field_sources["name"] == "override"

    @pytest.mark.parametrize(
        "overrides",
        [
            pytest.param([], id="root-list"),
            pytest.param({"section": 3}, id="nested-scalar"),
        ],
    )
    def test_invalid_override_containers_fail_before_reading_dotfiles(
        self, tmp_path: Path, overrides: object
    ) -> None:
        config = ReloadRoot.load(read_dotfiles=False, overrides={"name": "first"})

        with pytest.raises(TypeError):
            config.reload(
                env_dir=tmp_path / "missing",
                read_dotfiles=True,
                overrides=cast(Any, overrides),
            )

        assert config.name == "first"
        config.reload()
        assert config.name == "first"
        assert config.field_sources["name"] == "override"

    def test_replay_ignores_later_mutation_of_the_callers_mapping(self) -> None:
        tags = ["one"]
        overrides: dict[str, Any] = {"tags": tags, "section": {"port": 5433}}
        config = ReloadRoot.load(read_dotfiles=False, overrides=overrides)

        tags.append("late")
        overrides["name"] = "late"
        cast(dict[str, Any], overrides["section"])["port"] = 9999

        config.reload()

        assert config.tags == ["one"]
        assert config.name == "root"
        assert config.section.port == 5433

    @pytest.mark.parametrize("overrides", [None, {}], ids=["absent", "empty"])
    def test_override_free_config_remains_picklable(
        self, overrides: dict[str, object] | None
    ) -> None:
        config = ReloadRoot.load(read_dotfiles=False, overrides=overrides)

        restored = pickle.loads(pickle.dumps(config))

        assert restored.is_loaded is True
        assert restored.name == "root"
        assert restored.section.is_loaded is True

    def test_nested_empty_replacement_clears_the_record_and_restores_pickling(self) -> None:
        config = ReloadRoot.load(read_dotfiles=False, overrides={"name": "from-override"})

        config.reload(overrides={"section": {}})

        assert config.name == "root"
        assert config.section.port == 10
        assert pickle.loads(pickle.dumps(config)).name == "root"

    @pytest.mark.parametrize(
        "replacement", [{"name": "reject"}, {}], ids=["replacement", "clearing"]
    )
    def test_post_load_failure_preserves_the_previous_record(
        self, monkeypatch: pytest.MonkeyPatch, replacement: dict[str, object]
    ) -> None:
        class Strict(DotEnvConfig):
            env_prefix = "RLD_POST_LOAD_RECORD_"
            name: str = Field(default="default")

            def post_load(self) -> list[ValidationError] | None:
                if self.name == "reject":
                    return [
                        ValidationError(field_name="name", value=self.name, error_msg="rejected")
                    ]
                return None

        config = Strict.load(read_dotfiles=False, overrides={"name": "first"})
        loaded_with = config.loaded_with()
        monkeypatch.setenv("RLD_POST_LOAD_RECORD_NAME", "reject")

        with pytest.raises(ValidationError, match="rejected"):
            config.reload(overrides=replacement)

        assert config.name == "first"
        assert config.field_sources["name"] == "override"
        assert config.loaded_with() is loaded_with
        monkeypatch.delenv("RLD_POST_LOAD_RECORD_NAME")
        config.reload()
        assert config.name == "first"
        assert config.field_sources["name"] == "override"

    def test_io_failure_preserves_the_previous_record_and_load_parameters(
        self, tmp_path: Path
    ) -> None:
        config = ReloadRoot.load(read_dotfiles=False, overrides={"name": "first"})
        loaded_with = config.loaded_with()

        with pytest.raises(FileNotFoundError):
            config.reload(
                env_dir=tmp_path / "missing",
                read_dotfiles=True,
                overrides={"name": "second"},
            )

        assert config.name == "first"
        assert config.loaded_with() is loaded_with
        config.reload()
        assert config.name == "first"
        assert config.field_sources["name"] == "override"
        assert config.loaded_with() == loaded_with

    def test_clearing_a_required_override_rolls_back_when_the_field_is_missing(self) -> None:
        class Required(DotEnvConfig):
            env_prefix = "RLD_REQUIRED_RECORD_"
            host: str = Field()

        config = Required.load(read_dotfiles=False, overrides={"host": "from-override"})

        with pytest.raises(MissingFieldError):
            config.reload(overrides={})

        assert config.host == "from-override"
        assert config.field_sources["host"] == "override"
        config.reload()
        assert config.host == "from-override"
        assert config.field_sources["host"] == "override"

    def test_bare_reload_replays_an_exact_string_override_through_the_hooks(self) -> None:
        class Hooked(DotEnvConfig):
            env_prefix = "RLD_STR_HOOK_"
            text: str = Field(default="default")

            @field_validator("text", mode="before")
            def uppercase(self, value: str, ctx: ValidatorContext) -> str:
                return value.upper()

            @field_validator("text")
            def decorate(self, value: str, ctx: ValidatorContext) -> str:
                return f"{value}!"

        config = Hooked.load(read_dotfiles=False, overrides={"text": "lower"})
        assert config.text == "LOWER!"

        config.reload()

        # The raw string is replayed, not the decorated "LOWER!" (which would
        # become "LOWER!!" if the post-hook value had been recorded).
        assert config.text == "LOWER!"

    def test_nested_section_reload_replays_recorded_overrides_from_load(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = ReloadRoot.load(
            read_dotfiles=False,
            overrides={"name": "layered", "section": {"port": 5433}},
        )
        assert config.section.port == 5433
        assert dict(config.section.field_sources) == {"host": "default", "port": "override"}

        monkeypatch.setenv("RLD_SECTION_HOST", "db.internal")
        config.section.reload(read_dotfiles=False)

        assert config.section.port == 5433
        assert config.section.host == "db.internal"
        assert dict(config.section.field_sources) == {"host": "environ", "port": "override"}

    def test_nested_section_reload_replays_overrides_applied_via_with_overrides(self) -> None:
        config = ReloadRoot.load(
            read_dotfiles=False,
            overrides={"section": {"host": "pinned"}},
        )
        copy = config.with_overrides({"section": {"port": 5433}})

        copy.section.reload(read_dotfiles=False)

        assert copy.section.host == "pinned"
        assert copy.section.port == 5433
        assert dict(copy.section.field_sources) == {"host": "override", "port": "override"}

        # Source section was never mutated and still replays only its own override.
        config.section.reload(read_dotfiles=False)
        assert config.section.host == "pinned"
        assert config.section.port == 10
        assert dict(config.section.field_sources) == {"host": "override", "port": "default"}

    def test_direct_nested_section_with_overrides_replays_on_section_reload(self) -> None:
        config = ReloadRoot.load(read_dotfiles=False)
        section_copy = config.section.with_overrides(port=5433)

        section_copy.reload(read_dotfiles=False)

        assert section_copy.port == 5433
        assert dict(section_copy.field_sources) == {"host": "default", "port": "override"}

        config.section.reload(read_dotfiles=False)
        assert config.section.port == 10
        assert config.section.field_sources["port"] == "default"

    def test_deeply_nested_section_reload_replays_and_clearing_resets_all_levels(self) -> None:
        config = ReloadDeepRoot.load(
            read_dotfiles=False,
            overrides={"middle": {"label": "custom", "leaf": {"port": 9000}}},
        )

        # Direct reload at middle replays both middle and leaf overrides, and
        # keeps leaf's own record intact for a subsequent direct leaf reload.
        config.middle.reload(read_dotfiles=False)
        assert config.middle.label == "custom"
        assert config.middle.leaf.port == 9000
        assert config.middle.leaf.field_sources["port"] == "override"

        config.middle.leaf.reload(read_dotfiles=False)
        assert config.middle.leaf.port == 9000
        assert config.middle.leaf.field_sources["port"] == "override"

        # Nested section with recorded overrides refuses pickling just like root.
        with pytest.raises(TypeError, match="recorded overrides"):
            pickle.dumps(config.middle)
        with pytest.raises(TypeError, match="recorded overrides"):
            pickle.dumps(config.middle.leaf)

        # Clearing on root recursively clears every nested section's record so
        # direct nested reloads no longer replay stale overrides and sections
        # become picklable again.
        config.reload(overrides={})
        config.middle.reload(read_dotfiles=False)
        config.middle.leaf.reload(read_dotfiles=False)

        assert config.middle.label == "mid"
        assert config.middle.field_sources["label"] == "default"
        assert config.middle.leaf.port == 10
        assert config.middle.leaf.field_sources["port"] == "default"
        assert pickle.loads(pickle.dumps(config.middle.leaf)).port == 10

    def test_root_only_override_keeps_untouched_nested_section_picklable(self) -> None:
        config = ReloadRoot.load(read_dotfiles=False, overrides={"name": "only-root"})

        with pytest.raises(TypeError, match="recorded overrides"):
            pickle.dumps(config)
        restored_section = pickle.loads(pickle.dumps(config.section))
        assert restored_section.port == 10
        assert restored_section.host == "localhost"


class TestReloadOptionalSectionPolicies:
    """The inherited finiteness policy of an optional nested section is a
    schema property, so it governs every reload of the section — rejecting,
    deactivating, and re-activating it — and describe() keeps reporting it."""

    def test_strict_finiteness_policy_governs_an_optional_section_across_reload(
        self, tmp_path: Path
    ) -> None:
        class Ratios(DotEnvConfig):
            env_prefix = "APP_RATIO_"
            ratio: float = Field(default=1.0)

        class StrictApp(DotEnvConfig):
            env_prefix = "APP_"
            allow_non_finite = False
            ratios: Ratios | None = Field(default=None)

        (tmp_path / ".env").write_text("APP_RATIO_RATIO=2.5\n")
        config = StrictApp.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert config.ratios is not None
        assert config.ratios.ratio == 2.5

        # The inherited policy still reaches the section's leaf on display.
        fields = json.loads(StrictApp.describe(output_format="json"))["fields"]
        ratio_row = next(f for f in fields if f["field_name"] == "ratios.ratio")
        assert "finite" in ratio_row["constraints"]

        (tmp_path / ".env").write_text("APP_RATIO_RATIO=nan\n")
        with pytest.raises(ConstraintViolationError) as exc_info:
            config.reload()
        assert exc_info.value.constraint == "finite"
        assert exc_info.value.env_var_name == "APP_RATIO_RATIO"
        # The failed reload leaves the last good section loaded.
        assert config.ratios is not None
        assert config.ratios.ratio == 2.5

        # A blank value deactivates the section again, and a valid one
        # re-activates it, under the same inherited policy.
        (tmp_path / ".env").write_text("APP_RATIO_RATIO=\n")
        config.reload()
        assert config.ratios is None

        (tmp_path / ".env").write_text("APP_RATIO_RATIO=3.5\n")
        config.reload()
        assert config.ratios is not None
        assert config.ratios.ratio == 3.5

    def test_child_finiteness_override_survives_reload(self, tmp_path: Path) -> None:
        class LooseRatios(DotEnvConfig):
            env_prefix = "APP_LOOSE_"
            allow_non_finite = True
            ratio: float = Field(default=1.0)

        class StrictApp(DotEnvConfig):
            env_prefix = "APP_"
            allow_non_finite = False
            loose: LooseRatios | None = Field(default=None)

        (tmp_path / ".env").write_text("APP_LOOSE_RATIO=inf\n")
        config = StrictApp.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert config.loose is not None
        assert config.loose.ratio == math.inf

        (tmp_path / ".env").write_text("APP_LOOSE_RATIO=-inf\n")
        config.reload()
        assert config.loose is not None
        assert config.loose.ratio == -math.inf

    def test_field_finiteness_override_survives_reload(self, tmp_path: Path) -> None:
        class Ratios(DotEnvConfig):
            env_prefix = "APP_FIELD_RATIO_"
            ratio: float = Field(default=1.0, finite=False)

        class StrictApp(DotEnvConfig):
            env_prefix = "APP_"
            allow_non_finite = False
            ratios: Ratios | None = Field(default=None)

        (tmp_path / ".env").write_text("APP_FIELD_RATIO_RATIO=nan\n")
        config = StrictApp.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert config.ratios is not None
        assert math.isnan(config.ratios.ratio)

        fields = json.loads(StrictApp.describe(output_format="json"))["fields"]
        ratio_row = next(f for f in fields if f["field_name"] == "ratios.ratio")
        assert ratio_row["constraints"] == "-"

        (tmp_path / ".env").write_text("APP_FIELD_RATIO_RATIO=inf\n")
        config.reload()
        assert config.ratios is not None
        assert config.ratios.ratio == math.inf


class TestReloadOptionalSectionOverrides:
    """`reload()` replays both activation and `None` deactivation overrides on
    `Optional[NestedConfig]` sections, and `reload(overrides={})` restores
    environment-driven activation."""

    def test_reload_replays_activation_and_deactivation_overrides_and_clears_them(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class OptCache(DotEnvConfig):
            env_prefix = "RLD_OPT_CACHE_"
            host: str = Field(default="localhost")
            port: int = Field(default=6379)

        class App(DotEnvConfig):
            env_prefix = "RLD_OPT_APP_"
            cache: OptCache | None = Field(default=None)

        # 1. Activation override survives bare reload() and picks up new sibling env values.
        cfg = App.load(env_dir=tmp_path, load_local=False, overrides={"cache": {"host": "ovr"}})
        assert cfg.cache is not None
        assert cfg.cache.host == "ovr"
        assert cfg.cache.port == 6379

        (tmp_path / ".env").write_text("RLD_OPT_CACHE_PORT=6380\n")
        cfg.reload()
        assert cfg.cache is not None
        assert cfg.cache.host == "ovr"
        assert cfg.cache.port == 6380
        assert dict(cfg.cache.field_sources) == {"host": "override", "port": "dotenv"}

        # Clearing overrides lets the environment govern activation again.
        (tmp_path / ".env").write_text("")
        cfg.reload(overrides={})
        assert cfg.cache is None

        # 2. Deactivation override (None) suppresses env activation across bare reload().
        monkeypatch.setenv("RLD_OPT_CACHE_HOST", "env-redis")
        cfg.reload(overrides={"cache": None})
        assert cfg.cache is None

        cfg.reload()
        assert cfg.cache is None

        # Clearing the None override restores env-driven activation.
        cfg.reload(overrides={})
        assert cfg.cache is not None
        assert cfg.cache.host == "env-redis"
        assert cfg.cache.field_sources["host"] == "environ"

        # 3. Activation via with_overrides() from None replays on bare reload().
        monkeypatch.delenv("RLD_OPT_CACHE_HOST")
        inactive = App.load(read_dotfiles=False)
        assert inactive.cache is None
        activated = inactive.with_overrides({"cache": {"host": "from-with-overrides"}})
        assert activated.cache is not None
        assert activated.cache.host == "from-with-overrides"

        activated.reload()
        assert activated.cache is not None
        assert activated.cache.host == "from-with-overrides"
        assert activated.cache.field_sources["host"] == "override"
        assert inactive.cache is None


class TestReloadExtraPolicyScope:
    """A dotenv-only unknown-key scan is replayed and rolled back by reload()."""

    def test_reload_does_not_scan_new_ambient_keys(self, tmp_path: Path, monkeypatch) -> None:
        class Config(DotEnvConfig):
            extra_policy = "forbid"
            extra_policy_scope = "dotenv"
            port: int = Field(default=1)

        dotenv_path = tmp_path / ".env"
        dotenv_path.write_text("PORT=8000\n")
        config = Config.load(env_dir=tmp_path)

        monkeypatch.setenv("PORT_TYPO", "1")
        dotenv_path.write_text("PORT=9000\n")
        config.reload()

        assert config.port == 9000

    def test_reload_rolls_back_when_a_dotfile_typo_appears(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            extra_policy = "forbid"
            extra_policy_scope = "dotenv"
            port: int = Field(default=1)

        dotenv_path = tmp_path / ".env"
        dotenv_path.write_text("PORT=8000\n")
        config = Config.load(env_dir=tmp_path)
        before = dict(vars(config))

        dotenv_path.write_text("PORT=9000\nPORT_TYPO=1\n")
        with pytest.raises(UnknownFieldError):
            config.reload()

        assert vars(config) == before
        assert config.port == 8000


class TestReloadNestedSensitiveSections:
    """A sensitive section keeps masking and sensitivity across reload()."""

    def test_pickle_round_trip_preserves_child_sensitivity(self) -> None:
        app = ReloadSensitiveRoot.load_from_dict({})

        restored = pickle.loads(pickle.dumps(app))
        restored_child = pickle.loads(pickle.dumps(app.creds))

        assert repr(restored.creds) == "ReloadSensitiveCreds(token='**********')"
        assert list(restored.creds.iter_sensitive_values()) == ["pickle-secret"]
        assert repr(restored_child) == "ReloadSensitiveCreds(token='**********')"
        assert list(restored_child.iter_sensitive_values()) == ["pickle-secret"]

    def test_root_reload_masks_a_failing_leaf_and_rolls_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "RLD_NS_CREDS_"
            token: str = Field(min_length=40)

        class App(DotEnvConfig):
            env_prefix = "RLD_NS_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        monkeypatch.setenv("RLD_NS_CREDS_TOKEN", "a" * 40)
        app = App.load(read_dotfiles=False)
        before = dict(vars(app))
        before_creds = app.creds
        assert repr(app.creds) == "Creds(token='**********')"

        monkeypatch.setenv("RLD_NS_CREDS_TOKEN", "hunter2-reload")
        with pytest.raises(ConstraintViolationError) as exc_info:
            app.reload()

        assert_secret_absent_from_chain(exc_info.value, "hunter2-reload")
        assert vars(app) == before
        assert app.creds is before_creds
        assert app.creds.token == "a" * 40
        assert repr(app.creds) == "Creds(token='**********')"

        monkeypatch.setenv("RLD_NS_CREDS_TOKEN", "b" * 40)
        assert app.reload() is app
        assert repr(app.creds) == "Creds(token='**********')"
        assert list(app.creds.iter_sensitive_values()) == ["b" * 40]

    def test_failed_reload_does_not_finalize_a_shared_default_resource(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class Creds(DotEnvConfig):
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
            env_prefix = "RLD_NS_RESOURCE_"
            creds: Creds | None = Field(default_factory=lambda: shared, sensitive=True)
            port: int = Field(default=1)

        app = App.load(read_dotfiles=False, read_environ=False)
        original_child = app.creds
        monkeypatch.setenv("RLD_NS_RESOURCE_PORT", "not-an-int")

        with pytest.raises(TypeCoercionError):
            app.reload(read_environ=True)
        gc.collect()

        assert resource.closed is False
        assert app.creds is original_child
        assert repr(app.creds) == "Creds(token='**********')"
        assert "shared-secret" in repr(shared)

    def test_successful_reload_does_not_finalize_a_shared_default_resource(self) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class Creds(DotEnvConfig):
            env_prefix = "RLD_NS_SUCCESS_RESOURCE_CREDS_"
            token: str = Field(default="shared-secret")

            def __init__(self) -> None:
                self.resource = Resource()

            def __del__(self) -> None:
                resource = getattr(self, "resource", None)
                if resource is not None:
                    resource.close()

        shared = Creds.load_from_dict({})
        resource = shared.resource

        class App(DotEnvConfig):
            env_prefix = "RLD_NS_SUCCESS_RESOURCE_"
            creds: Creds | None = Field(default_factory=lambda: shared, sensitive=True)

        app = App.load(read_dotfiles=False, read_environ=False)
        gc.collect()
        assert app.creds is not shared
        assert resource.closed is False

        # Drop the previous copy by committing a fresh successful reload.
        app.reload(read_dotfiles=False, read_environ=False)
        gc.collect()

        assert app.creds is not shared
        assert resource.closed is False
        assert repr(app.creds) == "Creds(token='**********')"
        assert "shared-secret" in repr(shared)

    def test_direct_child_reload_masks_errors_and_keeps_sensitivity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "RLD_NS_CHILD_CREDS_"
            token: str = Field(min_length=40)

        class App(DotEnvConfig):
            env_prefix = "RLD_NS_CHILD_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        monkeypatch.setenv("RLD_NS_CHILD_CREDS_TOKEN", "a" * 40)
        child = App.load(read_dotfiles=False).creds
        assert repr(child) == "Creds(token='**********')"

        monkeypatch.setenv("RLD_NS_CHILD_CREDS_TOKEN", "hunter2-child-reload")
        with pytest.raises(ConstraintViolationError) as exc_info:
            child.reload()

        assert_secret_absent_from_chain(exc_info.value, "hunter2-child-reload")
        assert child.token == "a" * 40
        assert repr(child) == "Creds(token='**********')"

        monkeypatch.setenv("RLD_NS_CHILD_CREDS_TOKEN", "b" * 40)
        assert child.reload() is child
        assert repr(child) == "Creds(token='**********')"
        assert list(child.iter_sensitive_values()) == ["b" * 40]


class TestReloadNonBoolOptions:
    """reload() validates boolean load knobs before file I/O and leaves state intact."""

    @pytest.mark.parametrize(
        "option_name",
        ["override", "read_dotfiles", "read_environ", "load_local"],
    )
    @pytest.mark.parametrize(
        "invalid",
        ["false", 0, ["hunter2"]],
        ids=["str", "int", "list"],
    )
    def test_reload_rejects_non_bool_options_before_file_io(
        self, tmp_path: Path, option_name: str, invalid: Any
    ) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="default")

        present_dir = tmp_path / "present"
        present_dir.mkdir()
        (present_dir / ".env").write_text("VALUE=from-dotfile\n", encoding="utf-8")
        config = Config.load(
            env_dir=present_dir,
            read_dotfiles=True,
            read_environ=False,
            load_local=False,
        )
        assert config.value == "from-dotfile"
        kwargs: dict[str, Any] = {option_name: invalid, "env_dir": tmp_path / "missing"}

        with pytest.raises(TypeError) as exc_info:
            config.reload(**kwargs)

        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")
        assert config.value == "from-dotfile"
