"""Behavioural tests for single-field loading through `DotEnvConfig.load_field()`.

`load_field()` resolves one leaf through the same cascade knobs, inherited
section policies, and field pipeline a full `load()` uses, but touches only
that field: unrelated required fields, `extra_policy`, and `post_load()` never
run. The path is a Python field path, and an unknown path, an environment
variable name, or a nested section container fails before any dotfile I/O.
`load_field_with_source()` is the same lookup returning the supplying
`FieldSource` as well, and both accept `require_explicit=True` to reject a
value that would fall back to the field's own default.
"""

import logging
from enum import StrEnum
from functools import reduce
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

import pytest

from dotenvmodel import (
    LOGGER_NAME,
    ConstraintViolationError,
    DotEnvConfig,
    DotenvLayer,
    Field,
    FieldSource,
    Json,
    LoadParams,
    MissingFieldError,
    MultipleValidationErrors,
    PostgresDsn,
    SecretStr,
    TypeCoercionError,
    UnknownFieldError,
    ValidationError,
    ValidatorContext,
    field_validator,
    read_env_files,
    resolve_load_params,
)
from tests.conftest import assert_secret_absent_from_chain


class Database(DotEnvConfig):
    env_prefix = "LFD_"
    host: str = Field(default="localhost")
    port: int = Field(default=5432, ge=1, le=65535)


class Cache(DotEnvConfig):
    env_prefix = "LFC_"
    url: str = Field(default="redis://localhost:6379")


class Cluster(DotEnvConfig):
    env_prefix = "LFK_"
    primary: Database = Field(default_factory=Database)
    cache: Cache = Field(default_factory=Cache)


class App(DotEnvConfig):
    env_prefix = "LF_"
    log_level: str = Field(default="INFO")
    db: Database = Field(default_factory=Database)
    cluster: Cluster = Field(default_factory=Cluster)


type _ClusterAlias = Cluster


class AliasedRoot(DotEnvConfig):
    env_prefix = "LFA_"
    cluster: _ClusterAlias = Field(default_factory=Cluster)


class EnvMapConfig(DotEnvConfig):
    """Schema for explicit-`environ` lookups: aliases, templates, and an opt-out.

    `endpoint` resolves from the dotfile layer or from its own `${LFEM_HOST}`
    template, `raw_endpoint` opts out of interpolation, and `port` carries a
    legacy alias so alias order inside one mapping is observable.
    """

    env_prefix = "LFEM_"
    log_level: str = Field(default="INFO")
    port: int = Field(default=8000, alias=["LFEM_PORT", "LFEM_LEGACY_PORT"])
    endpoint: str = Field(default="http://${LFEM_HOST}:80")
    raw_endpoint: str = Field(default="", interpolate=False)


class SelectorConfig(DotEnvConfig):
    """Schema with a class-scoped selector, for ambient-selector tests."""

    env_selector_var = "LFH_SELECTOR"
    env_prefix = "LFH_"
    log_level: str = Field(default="INFO")
    data_dir: Path = Field(default="var/data", resolve_relative_to="env_dir")


def _leaf_value(instance: DotEnvConfig, dotted_name: str) -> object:
    """Read a loaded value by its dotted field path (the path `load_field()` took)."""
    return reduce(getattr, dotted_name.split("."), instance)


def _leaf_owner(instance: DotEnvConfig, dotted_name: str) -> DotEnvConfig:
    """The section instance that declares the leaf at *dotted_name*."""
    *parents, _leaf = dotted_name.split(".")
    return reduce(getattr, parents, instance)


def _leaf_source(instance: DotEnvConfig, dotted_name: str) -> FieldSource:
    """The `FieldSource` a full load recorded for the leaf at *dotted_name*."""
    return _leaf_owner(instance, dotted_name).field_sources[dotted_name.split(".")[-1]]


_stack_post_load_calls: list[str] = []


class StackDb(DotEnvConfig):
    env_prefix = "STACK_DB_"
    host: str = Field(default="localhost")
    port: int = Field(default=5432, ge=1, le=65535)


class StackAuth(DotEnvConfig):
    env_prefix = "STACK_AUTH_"
    token: SecretStr = Field(default=SecretStr("stack-default-token"))


class StackRoot(DotEnvConfig):
    """Assembled multi-section schema for `TestAssembledLeafParity`.

    Carries the pieces the cross-slice contract needs at once: an
    `env_selector_var`-chosen cascade over three layers, the process
    environment, `SectionPolicies` (`strip_strings`) inherited by nested
    sections, a required field only `load()` needs, `extra_policy="forbid"`,
    and `SecretStr` / `PostgresDsn` / `Path` leaves. Module-level so pickle
    and type checks see a stable class; the `post_load()` log is per-test
    state the owning tests clear before reading.
    """

    env_prefix = "STACK_"
    env_selector_var = "STACK_ENV"
    extra_policy = "forbid"
    strip_strings = True
    service_name: str = Field(default="stack")
    database_url: PostgresDsn = Field()
    data_dir: Path = Field(default=Path("/var/lib/stack"))
    db: StackDb = Field(default_factory=StackDb)
    auth: StackAuth = Field(default_factory=StackAuth)

    def post_load(self) -> None:
        _stack_post_load_calls.append("root")


def _remove_bang(value: str, ctx: ValidatorContext) -> str:
    """Inline `Field(validator=...)` hook: proves the inline hook still runs."""
    return f"{value}!"


class TestLeafPaths:
    """Only leaf paths resolve, and the schema walk runs before any I/O."""

    def test_top_level_leaf_resolves(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("LF_LOG_LEVEL=DEBUG\n")

        assert App.load_field("log_level", env_dir=tmp_path, read_environ=False) == "DEBUG"

    def test_nested_leaf_resolves(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("LFD_PORT=6543\n")

        assert App.load_field("db.port", env_dir=tmp_path, read_environ=False) == 6543

    def test_deeply_nested_leaf_resolves(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("LFD_HOST=primary.internal\nLFC_URL=redis://cache:6379\n")

        assert (
            App.load_field("cluster.primary.host", env_dir=tmp_path, read_environ=False)
            == "primary.internal"
        )
        assert (
            App.load_field("cluster.cache.url", env_dir=tmp_path, read_environ=False)
            == "redis://cache:6379"
        )

    def test_alias_typed_section_path_resolves(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("LFD_PORT=7777\n")

        assert (
            AliasedRoot.load_field("cluster.primary.port", env_dir=tmp_path, read_environ=False)
            == 7777
        )

    @pytest.mark.parametrize(
        ("field_name", "expected_leaf"),
        [
            ("db", "db.port"),
            ("cluster", "cluster.cache.url"),
            ("cluster.primary", "cluster.primary.port"),
        ],
    )
    def test_section_container_is_rejected(self, field_name: str, expected_leaf: str) -> None:
        with pytest.raises(ValueError) as exc_info:
            App.load_field(field_name)

        message = str(exc_info.value)
        assert "nested config section" in message
        assert expected_leaf in message

    def test_fieldless_section_is_rejected(self) -> None:
        class Empty(DotEnvConfig):
            env_prefix = "LFE_"

        class Root(DotEnvConfig):
            empty: Empty = Field(default_factory=Empty)

        with pytest.raises(ValueError) as exc_info:
            Root.load_field("empty")

        assert "nested config section" in str(exc_info.value)
        assert "declares no fields" in str(exc_info.value)

        # A schema whose only field is that fieldless section has no leaves at
        # all, so an unknown path has nothing to enumerate.
        with pytest.raises(ValueError) as missing_info:
            Root.load_field("missing")

        assert "declares no leaf fields" in str(missing_info.value)

    def test_environment_variable_name_is_rejected(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            App.load_field("LF_LOG_LEVEL")

        message = str(exc_info.value)
        assert "'log_level'" in message
        assert "Python field path" in message

    def test_unknown_path_lists_the_available_leaves(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            App.load_field("db.missing")

        message = str(exc_info.value)
        assert "available leaf field paths" in message
        assert "db.port" in message

    @pytest.mark.parametrize(
        "field_name", ["missing", "db.port.value", "LF_LOG_LEVEL", "db", "cluster.primary"]
    )
    def test_invalid_path_fails_before_any_dotfile_is_read(
        self, tmp_path: Path, field_name: str
    ) -> None:
        missing_dir = tmp_path / "does-not-exist"

        with pytest.raises(ValueError):
            App.load_field(field_name, env_dir=missing_dir)

        # The same unreadable env_dir does raise once the path is valid, so the
        # ValueError above proves the schema check ran first.
        with pytest.raises(FileNotFoundError):
            App.load_field("db.port", env_dir=missing_dir)


class TestCascadeParity:
    """Every load knob resolves the single field exactly as a full load does."""

    @pytest.fixture
    def cascade(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        (tmp_path / ".env").write_text("LF_LOG_LEVEL=base\nLFD_PORT=5000\n")
        (tmp_path / ".env.local").write_text("LF_LOG_LEVEL=local\n")
        (tmp_path / ".env.dev").write_text("LF_LOG_LEVEL=dev\nLFD_PORT=5001\n")
        (tmp_path / ".env.prod").write_text("LF_LOG_LEVEL=prod\n")
        (tmp_path / ".env.prod.local").write_text("LF_LOG_LEVEL=prod-local\n")
        monkeypatch.setenv("LF_LOG_LEVEL", "environ")
        return tmp_path

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({}, "environ"),
            ({"override": True}, "dev"),
            ({"override": False}, "environ"),
            ({"read_environ": False}, "dev"),
            ({"env": "prod"}, "environ"),
            ({"env": "prod", "read_environ": False}, "prod-local"),
            ({"env": "prod", "read_environ": False, "load_local": False}, "prod"),
            ({"read_dotfiles": False}, "environ"),
            ({"read_dotfiles": False, "read_environ": False}, "INFO"),
        ],
        ids=[
            "process-env-wins",
            "override-promotes-dotfiles",
            "explicit-override-false",
            "read-environ-false",
            "explicit-env-still-loses-process-env",
            "prod-cascade-includes-local",
            "prod-cascade-without-local",
            "no-dotfiles",
            "hermetic-defaults",
        ],
    )
    def test_single_field_matches_a_full_load(
        self, cascade: Path, kwargs: dict[str, Any], expected: str
    ) -> None:
        field = App.load_field("log_level", env_dir=cascade, **kwargs)

        assert field == expected
        assert App.load(env_dir=cascade, **kwargs).log_level == expected

    def test_nested_field_matches_a_full_load(self, cascade: Path) -> None:
        assert App.load_field("db.port", env_dir=cascade) == 5001
        assert App.load(env_dir=cascade).db.port == 5001

    def test_env_selector_var_chooses_the_cascade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".env.prod").write_text("LFS_LOG_LEVEL=prod-level\n")

        class Selected(DotEnvConfig):
            env_prefix = "LFS_"
            env_selector_var = "LFS_SELECTOR"
            log_level: str = Field(default="INFO")

        monkeypatch.setenv("LFS_SELECTOR", "prod")
        assert Selected.load_field("log_level", env_dir=tmp_path, read_environ=False) == (
            "prod-level"
        )
        assert Selected.load(env_dir=tmp_path, read_environ=False).log_level == "prod-level"

    def test_read_dotfiles_false_never_probes_env_dir(self, tmp_path: Path) -> None:
        assert App.load_field("log_level", read_dotfiles=False, env_dir=tmp_path / "missing") == (
            "INFO"
        )

    def test_single_field_reads_the_live_config_dotfile_reader(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dotenvmodel.config as config_module

        monkeypatch.delenv("LF_LOG_LEVEL", raising=False)

        def first_reader(*, params: LoadParams) -> DotenvLayer:
            return DotenvLayer(values={"LF_LOG_LEVEL": "first"}, base_dir=params.env_dir, files=())

        def second_reader(*, params: LoadParams) -> DotenvLayer:
            return DotenvLayer(values={"LF_LOG_LEVEL": "second"}, base_dir=params.env_dir, files=())

        monkeypatch.setattr(config_module, "read_env_files", first_reader)
        assert App.load_field("log_level", env_dir=tmp_path, read_environ=False) == "first"

        monkeypatch.setattr(config_module, "read_env_files", second_reader)
        assert App.load_field_with_source("log_level", env_dir=tmp_path, read_environ=False) == (
            "second",
            "dotenv",
        )


class TestIsolationFromWholeConfigLoading:
    """Loading one field never drags in the rest of the config's work."""

    def test_missing_unrelated_required_field_is_ignored(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFISO_"
            required_url: str = Field()
            port: int = Field(default=8000)

        (tmp_path / ".env").write_text("LFISO_PORT=9100\n")

        with pytest.raises(MissingFieldError):
            Config.load(env_dir=tmp_path, read_environ=False)
        assert Config.load_field("port", env_dir=tmp_path, read_environ=False) == 9100

    def test_forbid_extra_policy_is_never_enforced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFISO_"
            extra_policy = "forbid"
            port: int = Field(default=8000)

        monkeypatch.setenv("LFISO_PORT", "9100")
        monkeypatch.setenv("LFISO_UNKNOWN_SETTING", "1")

        with pytest.raises(UnknownFieldError):
            Config.load(read_dotfiles=False)
        assert Config.load_field("port", read_dotfiles=False) == 9100

    def test_warn_extra_policy_logs_nothing(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFISO_"
            extra_policy = "warn"
            port: int = Field(default=8000)

        monkeypatch.setenv("LFISO_PORT", "9100")
        monkeypatch.setenv("LFISO_UNKNOWN_SETTING", "1")

        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            assert Config.load_field("port", read_dotfiles=False) == 9100

        warnings = [record for record in caplog.records if record.name.startswith(LOGGER_NAME)]
        assert warnings == []

    def test_post_load_never_runs_on_the_root_or_a_section(self, tmp_path: Path) -> None:
        calls: list[str] = []

        class Inner(DotEnvConfig):
            env_prefix = "LFIN_"
            value: int = Field(default=1)

            def post_load(self) -> None:
                calls.append("inner")

        class Outer(DotEnvConfig):
            env_prefix = "LFOUT_"
            inner: Inner = Field(default_factory=Inner)
            value: int = Field(default=2)

            def post_load(self) -> None:
                calls.append("outer")

        (tmp_path / ".env").write_text("LFIN_VALUE=7\nLFOUT_VALUE=8\n")

        assert Outer.load_field("inner.value", env_dir=tmp_path, read_environ=False) == 7
        assert Outer.load_field("value", env_dir=tmp_path, read_environ=False) == 8
        assert calls == []

    def test_value_is_the_one_the_hook_would_have_rewritten(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFPOST_"
            level: str = Field(default="INFO")

            def post_load(self) -> None:
                self.level = self.level.upper()

        (tmp_path / ".env").write_text("LFPOST_LEVEL=debug\n")

        assert Config.load_field("level", env_dir=tmp_path, read_environ=False) == "debug"
        assert Config.load(env_dir=tmp_path, read_environ=False).level == "DEBUG"


class TestInheritedSectionPolicies:
    """A nested leaf resolves under its section's inherited policies."""

    def test_inherited_strip_policy_applies(self, tmp_path: Path) -> None:
        class Section(DotEnvConfig):
            env_prefix = "LFP_SECTION_"
            host: str = Field(default="localhost")

        class Root(DotEnvConfig):
            env_prefix = "LFP_"
            strip_strings = True
            section: Section = Field(default_factory=Section)

        (tmp_path / ".env").write_text('LFP_SECTION_HOST="  db.internal  "\n')

        assert (
            Root.load_field("section.host", env_dir=tmp_path, read_environ=False) == "db.internal"
        )
        assert Root.load(env_dir=tmp_path, read_environ=False).section.host == "db.internal"

    def test_field_level_strip_override_wins(self, tmp_path: Path) -> None:
        class Section(DotEnvConfig):
            env_prefix = "LFP_SECTION_"
            host: str = Field(default="localhost", strip=False)

        class Root(DotEnvConfig):
            env_prefix = "LFP_"
            strip_strings = True
            section: Section = Field(default_factory=Section)

        (tmp_path / ".env").write_text('LFP_SECTION_HOST="  db.internal  "\n')

        assert (
            Root.load_field("section.host", env_dir=tmp_path, read_environ=False)
            == "  db.internal  "
        )

    def test_inherited_policy_folds_through_intermediate_sections(self, tmp_path: Path) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "LFP_INNER_"
            host: str = Field(default="localhost")

        class Middle(DotEnvConfig):
            env_prefix = "LFP_MIDDLE_"
            strip_strings = True
            inner: Inner = Field(default_factory=Inner)

        class Root(DotEnvConfig):
            env_prefix = "LFP_"
            middle: Middle = Field(default_factory=Middle)

        (tmp_path / ".env").write_text('LFP_INNER_HOST="  deep.internal  "\n')

        assert (
            Root.load_field("middle.inner.host", env_dir=tmp_path, read_environ=False)
            == "deep.internal"
        )
        assert Root.load(env_dir=tmp_path, read_environ=False).middle.inner.host == "deep.internal"

    def test_owning_section_policy_overrides_the_inherited_value(self, tmp_path: Path) -> None:
        class Section(DotEnvConfig):
            env_prefix = "LFP_SECTION_"
            strip_strings = False
            host: str = Field(default="localhost")

        class Root(DotEnvConfig):
            env_prefix = "LFP_"
            strip_strings = True
            section: Section = Field(default_factory=Section)

        (tmp_path / ".env").write_text('LFP_SECTION_HOST="  db.internal  "\n')

        assert (
            Root.load_field("section.host", env_dir=tmp_path, read_environ=False)
            == "  db.internal  "
        )
        assert Root.load(env_dir=tmp_path, read_environ=False).section.host == "  db.internal  "

    def test_inherited_url_unquote_policy_applies(self, tmp_path: Path) -> None:
        class Section(DotEnvConfig):
            env_prefix = "LFU_SECTION_"
            password: SecretStr = Field()

        class Root(DotEnvConfig):
            env_prefix = "LFU_"
            url_unquote_secrets = False
            section: Section = Field(default_factory=Section)

        (tmp_path / ".env").write_text("LFU_SECTION_PASSWORD=p%40ss\n")

        field = Root.load_field("section.password", env_dir=tmp_path, read_environ=False)
        assert isinstance(field, SecretStr)
        assert field.get_secret_value() == "p%40ss"
        assert (
            Root.load(env_dir=tmp_path, read_environ=False).section.password.get_secret_value()
            == "p%40ss"
        )

    def test_inherited_interpolate_policy_applies(self, tmp_path: Path) -> None:
        class Section(DotEnvConfig):
            env_prefix = "LFI_SECTION_"
            url: str = Field()

        class Root(DotEnvConfig):
            env_prefix = "LFI_"
            interpolate_values = False
            section: Section = Field(default_factory=Section)

        (tmp_path / ".env").write_text("LFI_SECTION_URL=${LF_BASE}/api\n")

        field = Root.load_field("section.url", env_dir=tmp_path, read_environ=False)
        assert field == "${LF_BASE}/api"
        assert Root.load(env_dir=tmp_path, read_environ=False).section.url == "${LF_BASE}/api"


class TestSnapshotReuse:
    """One resolved `LoadParams` and one `DotenvLayer` serve every field lookup.

    The canonical multi-field pattern resolves the knobs once, reads the
    cascade once, and passes both to each `load_field()` call, so a caller
    reading N fields performs one cascade read instead of N.
    """

    @staticmethod
    def _layer(values: dict[str, str], base_dir: Path) -> DotenvLayer:
        return DotenvLayer(values=values, base_dir=base_dir, files=())

    @staticmethod
    def _params(
        env_dir: Path,
        *,
        read_dotfiles: bool = True,
        read_environ: bool = False,
        override: bool = False,
    ) -> LoadParams:
        """A record as the public resolver produces it, with the knobs pinned."""
        return resolve_load_params(
            "dev",
            override=override,
            env_dir=env_dir,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            load_local=False,
        )

    def test_snapshot_reuse_matches_a_full_load_across_fields(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text(
            "LF_LOG_LEVEL=DEBUG\nLFD_PORT=6543\nLFC_URL=redis://cache:6379\n"
        )
        params = resolve_load_params(env_dir=tmp_path, read_environ=False)
        layer = read_env_files(params=params)
        loaded = App.load(env_dir=tmp_path, read_environ=False)

        for dotted_name in ("log_level", "db.port", "cluster.cache.url"):
            assert App.load_field(dotted_name, params=params, dotenv_layer=layer) == (
                _leaf_value(loaded, dotted_name)
            ), dotted_name

    def test_recorded_read_dotfiles_false_cannot_switch_off_a_supplied_layer(
        self, tmp_path: Path
    ) -> None:
        """Tier-1 layer beats the Tier-2 `read_dotfiles=False` a record may carry."""
        layer = self._layer({"LF_LOG_LEVEL": "from-layer"}, tmp_path)

        assert (
            App.load_field(
                "log_level",
                params=self._params(tmp_path, read_dotfiles=False),
                dotenv_layer=layer,
            )
            == "from-layer"
        )

    def test_ambient_read_dotfiles_false_cannot_switch_off_a_supplied_layer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Tier-1 layer beats the Tier-3 `DOTENV_READ_DOTFILES=false` knob."""
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "false")
        layer = self._layer({"LF_LOG_LEVEL": "from-layer"}, tmp_path)

        assert App.load_field("log_level", dotenv_layer=layer) == "from-layer"

    def test_supplied_layer_ignores_a_malformed_ambient_read_dotfiles(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The knob governs a read that never happens, so it must not warn either."""
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "maybe")
        layer = self._layer({"LF_LOG_LEVEL": "from-layer"}, tmp_path)

        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            assert App.load_field("log_level", dotenv_layer=layer) == "from-layer"

        assert [r for r in caplog.records if "DOTENV_READ_DOTFILES" in r.getMessage()] == []

    def test_supplied_layer_bypasses_the_cascade_read_entirely(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No filesystem probe, duplicate-key warning, or snapshot-metadata check."""
        # A duplicate-key file that would warn and probe if the cascade ran.
        (tmp_path / ".env").write_text("LF_LOG_LEVEL=first\nLF_LOG_LEVEL=second\n")
        # Snapshot metadata deliberately disagrees with the explicit directory:
        # the caller supplied the values to use, not a location to validate.
        layer = self._layer({"LF_LOG_LEVEL": "from-layer"}, tmp_path / "snapshot-metadata")

        def _unexpected_filesystem_access(path: Path) -> bool:
            raise AssertionError(f"Unexpected filesystem access for {path}")

        for method_name in ("is_dir", "exists", "is_file", "is_fifo"):
            monkeypatch.setattr(Path, method_name, _unexpected_filesystem_access)

        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            value = App.load_field("log_level", env_dir=tmp_path, dotenv_layer=layer)

        assert value == "from-layer"
        assert [r for r in caplog.records if "Duplicate key" in r.getMessage()] == []

    def test_recorded_override_and_read_environ_drive_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The record's `override` and `read_environ` are honoured, not just its paths."""
        monkeypatch.setenv("LF_LOG_LEVEL", "from-environ")
        monkeypatch.setenv("DOTENV_OVERRIDE", "false")
        monkeypatch.setenv("DOTENV_READ_ENVIRON", "true")
        layer = self._layer({"LF_LOG_LEVEL": "from-layer"}, tmp_path)

        assert (
            App.load_field(
                "log_level",
                params=self._params(tmp_path, read_environ=False),
                dotenv_layer=layer,
            )
            == "from-layer"
        )
        assert (
            App.load_field(
                "log_level",
                params=self._params(tmp_path, read_environ=False),
                read_environ=True,
                dotenv_layer=layer,
            )
            == "from-environ"
        )
        assert (
            App.load_field(
                "log_level",
                params=self._params(tmp_path, override=True, read_environ=True),
                dotenv_layer=layer,
            )
            == "from-layer"
        )
        assert (
            App.load_field(
                "log_level",
                params=self._params(tmp_path, override=True, read_environ=True),
                override=False,
                dotenv_layer=layer,
            )
            == "from-environ"
        )

    def test_explicit_keyword_beats_the_recorded_knob(self, tmp_path: Path) -> None:
        (tmp_path / ".env.dev").write_text("LF_LOG_LEVEL=dev-level\n")
        (tmp_path / ".env.prod").write_text("LF_LOG_LEVEL=prod-level\n")
        params = self._params(tmp_path)

        assert App.load_field("log_level", params=params) == "dev-level"
        assert App.load_field("log_level", params=params, env="prod") == "prod-level"

        explicit_dir = tmp_path / "explicit"
        explicit_dir.mkdir()
        (explicit_dir / ".env.dev").write_text("LF_LOG_LEVEL=explicit-dir\n")
        assert App.load_field("log_level", params=params, env_dir=explicit_dir) == "explicit-dir"

    def test_load_local_follows_the_record_then_the_explicit_keyword(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".env").write_text("LF_LOG_LEVEL=base\n")
        (tmp_path / ".env.local").write_text("LF_LOG_LEVEL=local\n")
        params = self._params(tmp_path)  # load_local=False
        monkeypatch.setenv("DOTENV_LOAD_LOCAL", "true")

        assert App.load_field("log_level", params=params) == "base"
        assert App.load_field("log_level", params=params, load_local=True) == "local"

    def test_read_dotfiles_follows_the_record_then_the_explicit_keyword(
        self, tmp_path: Path
    ) -> None:
        missing_params = self._params(tmp_path / "missing", read_dotfiles=False)
        assert App.load_field("log_level", params=missing_params) == "INFO"

        (tmp_path / ".env").write_text("LF_LOG_LEVEL=from-dotfile\n")
        params = self._params(tmp_path, read_dotfiles=False)
        assert App.load_field("log_level", params=params) == "INFO"
        assert App.load_field("log_level", params=params, read_dotfiles=True) == "from-dotfile"

    def test_recorded_knobs_beat_the_ambient_tier(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".env.dev").write_text("LF_LOG_LEVEL=dev-level\n")
        (tmp_path / ".env.prod").write_text("LF_LOG_LEVEL=prod-level\n")
        monkeypatch.setenv("ENV", "prod")
        params = self._params(tmp_path)

        assert App.load_field("log_level", params=params) == "dev-level"
        assert App.load_field("log_level", env_dir=tmp_path) == "prod-level"

    def test_explicit_read_dotfiles_false_with_a_layer_is_rejected_before_schema_walk(
        self, tmp_path: Path
    ) -> None:
        layer = self._layer({"LF_LOG_LEVEL": "from-layer"}, tmp_path)

        with pytest.raises(ValueError) as exc_info:
            App.load_field(
                "no_such_field",
                env_dir=tmp_path / "missing",
                read_dotfiles=False,
                dotenv_layer=layer,
            )

        assert str(exc_info.value) == (
            "read_dotfiles=False contradicts dotenv_layer: nothing would be read from the "
            "layer. Omit one of them."
        )

    def test_invalid_env_name_fails_before_any_io(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The lexical name check runs ahead of the cascade read at every tier."""
        missing_dir = tmp_path / "missing"
        layer = self._layer({"LF_LOG_LEVEL": "from-layer"}, tmp_path)
        # `resolve_load_params()` rejects an invalid name, so a record that
        # carries one can only be constructed directly — the case an untyped
        # caller (a hand-built or deserialized record) can still produce.
        recorded = LoadParams(
            env="../etc",
            override=False,
            env_dir=tmp_path,
            read_dotfiles=True,
            read_environ=False,
            load_local=False,
        )

        with pytest.raises(ValueError, match="Invalid environment name"):
            App.load_field("log_level", env="../etc", env_dir=missing_dir)
        with pytest.raises(ValueError, match="Invalid environment name"):
            App.load_field("log_level", params=recorded, dotenv_layer=layer)

        monkeypatch.setenv("ENV", "../etc")
        with pytest.raises(ValueError, match="Invalid environment name"):
            App.load_field("log_level", env_dir=missing_dir)
        with pytest.raises(ValueError, match="Invalid environment name"):
            App.load_field("log_level", env_dir=missing_dir, dotenv_layer=layer)

    def test_field_interpolate_false_reads_the_raw_layer_view(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFSNAP_"
            interpolated: str = Field()
            literal: str = Field(interpolate=False)

        (tmp_path / ".env").write_text(
            "LFSNAP_BASE=base\n"
            "LFSNAP_INTERPOLATED=${LFSNAP_BASE}/api\n"
            "LFSNAP_LITERAL=${LFSNAP_BASE}/api\n"
        )
        params = resolve_load_params(env_dir=tmp_path, read_environ=False)
        layer = read_env_files(params=params)
        loaded = Config.load(env_dir=tmp_path, read_environ=False)

        assert layer.values["LFSNAP_LITERAL"] == "base/api"
        assert layer.raw_values["LFSNAP_LITERAL"] == "${LFSNAP_BASE}/api"
        assert Config.load_field("interpolated", params=params, dotenv_layer=layer) == (
            loaded.interpolated
        )
        assert Config.load_field("literal", params=params, dotenv_layer=layer) == (loaded.literal)
        assert loaded.literal == "${LFSNAP_BASE}/api"

    def test_non_interpolated_snapshot_is_not_reinterpolated(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFSNAP_"
            value: str = Field()

        (tmp_path / ".env").write_text("LFSNAP_BASE=base\nLFSNAP_VALUE=${LFSNAP_BASE}/api\n")
        params = resolve_load_params(env_dir=tmp_path, read_environ=False)
        layer = read_env_files(params=params, interpolate=False)

        assert Config.load_field("value", params=params, dotenv_layer=layer) == (
            "${LFSNAP_BASE}/api"
        )

    def test_string_default_template_resolves_against_the_supplied_layer(
        self, tmp_path: Path
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFSNAP_"
            api_url: str = Field(default="${LFSNAP_HOST}/api")

        layer = self._layer({"LFSNAP_HOST": "http://db.internal"}, tmp_path)

        assert (
            Config.load_field("api_url", params=self._params(tmp_path), dotenv_layer=layer)
            == "http://db.internal/api"
        )

    def test_string_default_template_honours_the_effective_read_environ(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFSNAP_"
            api_url: str = Field(default="${LFSNAP_HOST:-fallback}/api")

        monkeypatch.setenv("LFSNAP_HOST", "http://environ.internal")
        params = self._params(tmp_path)  # read_environ=False
        layer = self._layer({}, tmp_path)

        assert Config.load_field("api_url", params=params, dotenv_layer=layer) == "fallback/api"
        assert (
            Config.load_field("api_url", params=params, dotenv_layer=layer, read_environ=True)
            == "http://environ.internal/api"
        )


class TestSnapshotBoundaryValidation:
    """Mistyped boundary arguments fail before the schema walk and never echo values."""

    def test_non_load_params_reports_only_the_type(self) -> None:
        with pytest.raises(TypeError, match="LoadParams") as exc_info:
            # Deliberately invalid: exercises the runtime guard.
            App.load_field("log_level", params={"env": "hunter2"})  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_non_layer_dotenv_layer_reports_only_the_type(self) -> None:
        with pytest.raises(TypeError, match="DotenvLayer") as exc_info:
            # Deliberately invalid: exercises the runtime guard.
            App.load_field("log_level", dotenv_layer={"LF_LOG_LEVEL": "hunter2"})  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_boundary_check_precedes_the_schema_walk(self) -> None:
        """An unknown path would raise ValueError; the mistyped record wins first."""
        with pytest.raises(TypeError, match="LoadParams"):
            # Deliberately invalid: exercises the runtime guard.
            App.load_field("no_such_field", params={"env": "dev"})  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    def test_companion_method_rejects_mistyped_snapshot_arguments_without_echoing_values(
        self,
    ) -> None:
        with pytest.raises(TypeError, match="params must be a LoadParams") as params_info:
            App.load_field_with_source("log_level", params={"env": "hunter2"})  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        assert_secret_absent_from_chain(params_info.value, "hunter2")

        with pytest.raises(TypeError, match="dotenv_layer must be a DotenvLayer") as layer_info:
            App.load_field_with_source("log_level", dotenv_layer={"LF_LOG_LEVEL": "hunter2"})  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        assert_secret_absent_from_chain(layer_info.value, "hunter2")

    def test_companion_method_rejects_explicit_dotfile_opt_out_before_schema_walk(
        self, tmp_path: Path
    ) -> None:
        layer = DotenvLayer(values={"LF_LOG_LEVEL": "from-layer"}, base_dir=tmp_path, files=())

        with pytest.raises(ValueError) as exc_info:
            App.load_field_with_source(
                "no_such_field",
                env_dir=tmp_path / "missing",
                read_dotfiles=False,
                dotenv_layer=layer,
            )

        assert str(exc_info.value) == (
            "read_dotfiles=False contradicts dotenv_layer: nothing would be read from the "
            "layer. Omit one of them."
        )


class TestExplicitEnvironMapping:
    """`environ=` makes a caller's mapping the whole environment for one lookup.

    The mapping supplies field values, the `${VAR}` base for dotfile values,
    and the `${VAR}` base for string defaults. The process environment is not
    consulted for any of them, and an empty mapping is an explicit source that
    supplies nothing rather than a request to fall back.
    """

    def test_nested_leaf_resolves_from_the_mapping(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LFD_PORT", "1111")
        (tmp_path / ".env").write_text("LFD_PORT=2222\n")

        assert App.load_field_with_source(
            "db.port", env_dir=tmp_path, environ={"LFD_PORT": "6543"}
        ) == (6543, "environ")
        # With no mapping value and no dotfiles, the section leaf keeps its default.
        assert App.load_field("db.port", read_dotfiles=False, environ={}) == 5432

    def test_mapping_value_wins_and_reports_the_environ_source(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LFEM_LOG_LEVEL", "from-process")

        assert EnvMapConfig.load_field_with_source(
            "log_level", read_dotfiles=False, environ={"LFEM_LOG_LEVEL": "from-mapping"}
        ) == ("from-mapping", "environ")
        # The same lookup without a mapping still reads the process environment.
        assert EnvMapConfig.load_field_with_source("log_level", read_dotfiles=False) == (
            "from-process",
            "environ",
        )

    def test_read_only_mapping_proxy_is_accepted(self) -> None:
        values = MappingProxyType({"LFEM_LOG_LEVEL": "from-proxy"})

        assert EnvMapConfig.load_field_with_source(
            "log_level", read_dotfiles=False, environ=values
        ) == (
            "from-proxy",
            "environ",
        )

    def test_empty_mapping_never_falls_back_to_the_process_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LFEM_LOG_LEVEL", "from-process")

        assert EnvMapConfig.load_field_with_source(
            "log_level", read_dotfiles=False, environ={}
        ) == (
            "INFO",
            "default",
        )
        with pytest.raises(MissingFieldError):
            EnvMapConfig.load_field(
                "log_level", read_dotfiles=False, environ={}, require_explicit=True
            )

    def test_multi_alias_priority_stays_inside_the_mapping(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        observed: list[str] = []

        def record_ctx(value: int, ctx: ValidatorContext) -> int:
            observed.append(ctx.env_var_name)
            return value

        class AliasConfig(DotEnvConfig):
            env_prefix = "LFEM_"
            port: int = Field(
                default=8000, alias=["LFEM_PORT", "LFEM_LEGACY_PORT"], validator=record_ctx
            )

        monkeypatch.setenv("LFEM_PORT", "1111")

        assert (
            AliasConfig.load_field(
                "port", read_dotfiles=False, environ={"LFEM_LEGACY_PORT": "2222"}
            )
            == 2222
        )
        assert observed[-1] == "LFEM_LEGACY_PORT"

        assert (
            AliasConfig.load_field(
                "port",
                read_dotfiles=False,
                environ={"LFEM_PORT": "3333", "LFEM_LEGACY_PORT": "2222"},
            )
            == 3333
        )
        assert observed[-1] == "LFEM_PORT"

        # A mapping with neither alias never falls through to the process env.
        assert AliasConfig.load_field("port", read_dotfiles=False, environ={}) == 8000

    def test_mapping_stays_case_sensitive(self) -> None:
        assert (
            EnvMapConfig.load_field(
                "log_level", read_dotfiles=False, environ={"lfem_log_level": "lower"}
            )
            == "INFO"
        )
        assert (
            EnvMapConfig.load_field(
                "log_level", read_dotfiles=False, environ={"LFEM_LOG_LEVEL": "exact"}
            )
            == "exact"
        )

    def test_override_controls_the_dotfile_layer_against_the_mapping(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LFEM_LOG_LEVEL", "from-process")
        (tmp_path / ".env").write_text("LFEM_LOG_LEVEL=from-dotfile\n")

        assert EnvMapConfig.load_field_with_source(
            "log_level", env_dir=tmp_path, environ={"LFEM_LOG_LEVEL": "from-mapping"}
        ) == ("from-mapping", "environ")
        assert EnvMapConfig.load_field_with_source(
            "log_level",
            env_dir=tmp_path,
            override=True,
            environ={"LFEM_LOG_LEVEL": "from-mapping"},
        ) == ("from-dotfile", "dotenv")

    def test_mapping_beats_recorded_and_ambient_read_environ_opt_outs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        params = resolve_load_params(
            "dev", env_dir=tmp_path, read_dotfiles=False, read_environ=False, load_local=False
        )
        assert (
            EnvMapConfig.load_field(
                "log_level", params=params, environ={"LFEM_LOG_LEVEL": "from-mapping"}
            )
            == "from-mapping"
        )

        monkeypatch.setenv("DOTENV_READ_ENVIRON", "false")
        assert (
            EnvMapConfig.load_field(
                "log_level", read_dotfiles=False, environ={"LFEM_LOG_LEVEL": "from-mapping"}
            )
            == "from-mapping"
        )

        # A malformed ambient knob is never parsed, so it cannot warn either.
        monkeypatch.setenv("DOTENV_READ_ENVIRON", "maybe")
        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            assert (
                EnvMapConfig.load_field(
                    "log_level", read_dotfiles=False, environ={"LFEM_LOG_LEVEL": "from-mapping"}
                )
                == "from-mapping"
            )
        assert [r for r in caplog.records if "DOTENV_READ_ENVIRON" in r.getMessage()] == []

    @pytest.mark.parametrize(
        "mapping", [{}, {"LFEM_LOG_LEVEL": "hunter2"}], ids=["empty", "populated"]
    )
    def test_explicit_read_environ_false_with_a_mapping_is_rejected_before_schema_and_io(
        self, tmp_path: Path, mapping: dict[str, str]
    ) -> None:
        with pytest.raises(ValueError, match="read_environ=False contradicts environ"):
            EnvMapConfig.load_field(
                "no_such_field",
                env_dir=tmp_path / "missing",
                read_environ=False,
                environ=mapping,
            )

        with pytest.raises(ValueError, match="read_environ=False contradicts environ"):
            EnvMapConfig.load_field_with_source(
                "no_such_field",
                env_dir=tmp_path / "missing",
                read_environ=False,
                environ=mapping,
            )

    def test_boundary_checks_reject_mistyped_mappings_before_schema_and_io(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(TypeError, match="environ must be a Mapping") as not_mapping:
            # Deliberately invalid: exercises the runtime guard.
            EnvMapConfig.load_field(
                "no_such_field",
                env_dir=tmp_path / "missing",
                environ=["hunter2"],  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )
        assert_secret_absent_from_chain(not_mapping.value, "hunter2")

        with pytest.raises(TypeError, match="environ keys must be str") as bad_key:
            # Deliberately invalid: a bytes key is the realistic `os.environb` case.
            EnvMapConfig.load_field(
                "no_such_field",
                env_dir=tmp_path / "missing",
                environ={b"LFEM_LOG_LEVEL": "hunter2"},  # type: ignore[dict-item]  # ty: ignore[invalid-argument-type]
            )
        assert_secret_absent_from_chain(bad_key.value, "hunter2")

        with pytest.raises(TypeError, match="environ values must be str") as bad_value:
            # Deliberately invalid: exercises the runtime guard.
            EnvMapConfig.load_field(
                "no_such_field",
                env_dir=tmp_path / "missing",
                environ={"LFEM_LOG_LEVEL": {"nested": "hunter2"}},  # type: ignore[dict-item]  # ty: ignore[invalid-argument-type]
            )
        assert_secret_absent_from_chain(bad_value.value, "hunter2")

    def test_dotfile_values_interpolate_against_the_mapping_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LFEM_HOST", "ambient")
        (tmp_path / ".env").write_text(
            "LFEM_ENDPOINT=${LFEM_HOST}:8080\nLFEM_RAW_ENDPOINT=${LFEM_HOST}/raw\n"
        )

        assert EnvMapConfig.load_field_with_source(
            "endpoint", env_dir=tmp_path, environ={"LFEM_HOST": "mapped"}
        ) == ("mapped:8080", "dotenv")
        # An opted-out field still gets the files' text exactly as written.
        assert (
            EnvMapConfig.load_field(
                "raw_endpoint", env_dir=tmp_path, environ={"LFEM_HOST": "mapped"}
            )
            == "${LFEM_HOST}/raw"
        )

        # An empty mapping leaves the reference unresolved instead of leaking.
        assert EnvMapConfig.load_field("endpoint", env_dir=tmp_path, environ={}) == ":8080"

    def test_a_monkeypatched_reader_still_resolves_against_the_mapping(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The live reader stays the dotfile patch point, and its text uses the mapping."""
        import dotenvmodel.config as config_module

        monkeypatch.setenv("LFEM_HOST", "ambient")
        raw = {"LFEM_ENDPOINT": "${LFEM_HOST}:8080"}

        def reader(*, params: LoadParams, interpolate: bool = True) -> DotenvLayer:
            return DotenvLayer(values=dict(raw), base_dir=params.env_dir, files=(), raw_values=raw)

        monkeypatch.setattr(config_module, "read_env_files", reader)

        assert (
            EnvMapConfig.load_field("endpoint", env_dir=tmp_path, environ={"LFEM_HOST": "mapped"})
            == "mapped:8080"
        )

    def test_string_default_interpolates_against_the_mapping(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LFEM_HOST", "ambient")

        assert (
            EnvMapConfig.load_field(
                "endpoint", read_dotfiles=False, environ={"LFEM_HOST": "mapped"}
            )
            == "http://mapped:80"
        )
        assert EnvMapConfig.load_field("endpoint", read_dotfiles=False, environ={}) == "http://:80"

        # A dotfile value still outranks the mapping in the default's base.
        (tmp_path / ".env").write_text("LFEM_HOST=layer-host\n")
        assert (
            EnvMapConfig.load_field("endpoint", env_dir=tmp_path, environ={"LFEM_HOST": "mapped"})
            == "http://layer-host:80"
        )

    @pytest.mark.parametrize("field_set", [False, True], ids=["unset", "blank-fallback"])
    def test_blank_and_unset_defaults_interpolate_against_the_mapping(
        self, monkeypatch: pytest.MonkeyPatch, field_set: bool
    ) -> None:
        class RetriesConfig(DotEnvConfig):
            env_prefix = "LFEMR_"
            retries: int = Field(default="${LFEMR_FALLBACK}")

        monkeypatch.setenv("LFEMR_FALLBACK", "9")
        environ = {"LFEMR_FALLBACK": "3"}
        if field_set:
            environ["LFEMR_RETRIES"] = ""

        assert RetriesConfig.load_field("retries", read_dotfiles=False, environ=environ) == 3

    def test_a_supplied_layer_is_consumed_verbatim_under_a_mapping(self, tmp_path: Path) -> None:
        layer = DotenvLayer(
            values={"LFEM_ENDPOINT": "${LFEM_HOST}:9000"}, base_dir=tmp_path, files=()
        )

        assert EnvMapConfig.load_field_with_source(
            "endpoint", dotenv_layer=layer, environ={"LFEM_HOST": "mapped"}
        ) == ("${LFEM_HOST}:9000", "dotenv")


class TestHermeticEnvironLookup:
    """`read_dotfiles=False` + `environ=` with no `params` reads no ambient control knob.

    A caller who names every source — no dotfiles, one explicit mapping —
    gets a lookup that never consults `ENV`, the class's `env_selector_var`,
    or any `DOTENV_*` control variable, so a hostile or malformed ambient
    value can neither break, warn on, nor steer the resolution. Every other
    call shape keeps resolving its knobs from the process environment.
    """

    @pytest.fixture
    def observed_reader_params(self, monkeypatch: pytest.MonkeyPatch) -> list[LoadParams]:
        """Capture the params each lookup hands the dotfile reader patch point."""
        import dotenvmodel.config as config_module

        observed: list[LoadParams] = []

        def reader(*, params: LoadParams, interpolate: bool = True) -> DotenvLayer:
            observed.append(params)
            return DotenvLayer(values={}, base_dir=params.env_dir, files=(), raw_values={})

        monkeypatch.setattr(config_module, "read_env_files", reader)
        return observed

    @pytest.mark.parametrize(
        ("method_name", "expected"),
        [
            ("load_field", "from-mapping"),
            ("load_field_with_source", ("from-mapping", "environ")),
        ],
        ids=["load_field", "load_field_with_source"],
    )
    def test_an_invalid_ambient_selector_var_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch, method_name: str, expected: Any
    ) -> None:
        monkeypatch.setenv("LFH_SELECTOR", "../bad")
        monkeypatch.setenv("ENV", "dev")

        assert (
            getattr(SelectorConfig, method_name)(
                "log_level", read_dotfiles=False, environ={"LFH_LOG_LEVEL": "from-mapping"}
            )
            == expected
        )

    @pytest.mark.parametrize(
        ("method_name", "expected"),
        [
            ("load_field", "from-mapping"),
            ("load_field_with_source", ("from-mapping", "environ")),
        ],
        ids=["load_field", "load_field_with_source"],
    )
    def test_an_invalid_ambient_env_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch, method_name: str, expected: Any
    ) -> None:
        monkeypatch.setenv("ENV", "../bad")

        assert (
            getattr(EnvMapConfig, method_name)(
                "log_level", read_dotfiles=False, environ={"LFEM_LOG_LEVEL": "from-mapping"}
            )
            == expected
        )

    @pytest.mark.parametrize(
        ("method_name", "expected"),
        [
            ("load_field", "from-mapping"),
            ("load_field_with_source", ("from-mapping", "environ")),
        ],
        ids=["load_field", "load_field_with_source"],
    )
    def test_malformed_ambient_boolean_knobs_never_warn(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        method_name: str,
        expected: Any,
    ) -> None:
        monkeypatch.setenv("ENV", "dev")
        monkeypatch.setenv("DOTENV_OVERRIDE", "not-a-bool")
        monkeypatch.setenv("DOTENV_LOAD_LOCAL", "not-a-bool")

        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            result = getattr(EnvMapConfig, method_name)(
                "log_level", read_dotfiles=False, environ={"LFEM_LOG_LEVEL": "from-mapping"}
            )

        assert result == expected
        assert caplog.records == []

    def test_a_hostile_ambient_dotenv_dir_cannot_move_the_path_anchor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        hostile = tmp_path / "hostile"
        hostile.mkdir()
        monkeypatch.setenv("DOTENV_DIR", str(hostile))

        anchored_mapped = (Path.cwd() / "var/mapped").resolve()
        anchored_default = (Path.cwd() / "var/data").resolve()

        # A mapped value and the field default both anchor to the cwd, never
        # to the ambient DOTENV_DIR.
        assert (
            SelectorConfig.load_field(
                "data_dir", read_dotfiles=False, environ={"LFH_DATA_DIR": "var/mapped"}
            )
            == anchored_mapped
        )
        assert SelectorConfig.load_field_with_source(
            "data_dir", read_dotfiles=False, environ={}
        ) == (anchored_default, "default")

        # An explicit env_dir wins over the hostile ambient one, and an
        # explicit empty string is still spelled from the cwd.
        assert (
            SelectorConfig.load_field("data_dir", env_dir=tmp_path, read_dotfiles=False, environ={})
            == (tmp_path / "var/data").resolve()
        )
        assert (
            SelectorConfig.load_field("data_dir", env_dir="", read_dotfiles=False, environ={})
            == anchored_default
        )

    def test_the_reader_patch_point_receives_the_hermetic_defaults(
        self, observed_reader_params: list[LoadParams]
    ) -> None:
        assert EnvMapConfig.load_field_with_source(
            "log_level", read_dotfiles=False, environ={}
        ) == (
            "INFO",
            "default",
        )
        assert observed_reader_params == [
            LoadParams(
                env="dev",
                env_dir=Path.cwd(),
                override=False,
                read_dotfiles=False,
                read_environ=True,
                load_local=True,
            )
        ]

    @pytest.mark.parametrize(
        ("method_name", "expected"),
        [
            ("load_field", "INFO"),
            ("load_field_with_source", ("INFO", "default")),
        ],
        ids=["load_field", "load_field_with_source"],
    )
    def test_valid_ambient_knobs_cannot_steer_the_hermetic_defaults(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        observed_reader_params: list[LoadParams],
        method_name: str,
        expected: Any,
    ) -> None:
        monkeypatch.setenv("LFH_SELECTOR", "prod")
        monkeypatch.setenv("ENV", "staging")
        monkeypatch.setenv("DOTENV_DIR", str(tmp_path / "ambient"))
        monkeypatch.setenv("DOTENV_OVERRIDE", "true")
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "false")
        monkeypatch.setenv("DOTENV_READ_ENVIRON", "false")
        monkeypatch.setenv("DOTENV_LOAD_LOCAL", "false")

        result = getattr(SelectorConfig, method_name)("log_level", read_dotfiles=False, environ={})

        assert result == expected
        assert observed_reader_params == [
            LoadParams(
                env="dev",
                env_dir=Path.cwd(),
                override=False,
                read_dotfiles=False,
                read_environ=True,
                load_local=True,
            )
        ]

    @pytest.mark.parametrize(
        ("method_name", "expected"),
        [
            ("load_field", "INFO"),
            ("load_field_with_source", ("INFO", "default")),
        ],
        ids=["load_field", "load_field_with_source"],
    )
    def test_explicit_false_knobs_and_a_relative_env_dir_are_preserved(
        self,
        monkeypatch: pytest.MonkeyPatch,
        observed_reader_params: list[LoadParams],
        method_name: str,
        expected: Any,
    ) -> None:
        monkeypatch.setenv("DOTENV_OVERRIDE", "true")
        monkeypatch.setenv("DOTENV_LOAD_LOCAL", "true")

        result = getattr(SelectorConfig, method_name)(
            "log_level",
            env_dir="config",
            override=False,
            load_local=False,
            read_dotfiles=False,
            environ={},
        )

        assert result == expected
        assert observed_reader_params == [
            LoadParams(
                env="dev",
                env_dir=Path.cwd() / "config",
                override=False,
                read_dotfiles=False,
                read_environ=True,
                load_local=False,
            )
        ]

    def test_the_reader_patch_point_records_explicit_knobs(
        self,
        tmp_path: Path,
        observed_reader_params: list[LoadParams],
    ) -> None:
        assert (
            SelectorConfig.load_field(
                "log_level",
                env="test",
                env_dir=tmp_path,
                override=True,
                load_local=True,
                read_dotfiles=False,
                environ={},
            )
            == "INFO"
        )
        assert observed_reader_params == [
            LoadParams(
                env="test",
                env_dir=tmp_path,
                override=True,
                read_dotfiles=False,
                read_environ=True,
                load_local=True,
            )
        ]

    @pytest.mark.parametrize(
        ("method_name", "expected"),
        [
            ("load_field", "INFO"),
            ("load_field_with_source", ("INFO", "default")),
        ],
        ids=["load_field", "load_field_with_source"],
    )
    def test_test_environment_defaults_load_local_off(
        self, method_name: str, expected: Any, observed_reader_params: list[LoadParams]
    ) -> None:
        result = getattr(SelectorConfig, method_name)(
            "log_level", env="TEST", read_dotfiles=False, environ={}
        )

        assert result == expected
        assert observed_reader_params == [
            LoadParams(
                env="TEST",
                env_dir=Path.cwd(),
                override=False,
                read_dotfiles=False,
                read_environ=True,
                load_local=False,
            )
        ]

    @pytest.mark.parametrize("method_name", ["load_field", "load_field_with_source"])
    @pytest.mark.parametrize("env", ["", "../bad"], ids=["empty", "traversal"])
    def test_an_explicit_invalid_env_still_raises_in_hermetic_mode(
        self, monkeypatch: pytest.MonkeyPatch, method_name: str, env: str
    ) -> None:
        # A valid ambient ENV must not mask an explicitly invalid argument.
        monkeypatch.setenv("ENV", "dev")

        with pytest.raises(ValueError, match="Invalid environment name"):
            getattr(SelectorConfig, method_name)(
                "log_level", env=env, read_dotfiles=False, environ={"LFH_LOG_LEVEL": "x"}
            )

    @pytest.mark.parametrize(
        ("method_name", "expected"),
        [
            ("load_field", "INFO"),
            ("load_field_with_source", ("INFO", "default")),
        ],
        ids=["load_field", "load_field_with_source"],
    )
    def test_an_empty_mapping_activates_the_hermetic_branch(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        method_name: str,
        expected: Any,
    ) -> None:
        # Hostile and malformed ambient knobs, plus a process value the empty
        # mapping must not fall back to.
        monkeypatch.setenv("ENV", "../bad")
        monkeypatch.setenv("DOTENV_DIR", "/hostile-nonexistent")
        monkeypatch.setenv("DOTENV_OVERRIDE", "not-a-bool")
        monkeypatch.setenv("LFEM_LOG_LEVEL", "from-process")

        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            result = getattr(EnvMapConfig, method_name)(
                "log_level", read_dotfiles=False, environ={}
            )

        assert result == expected
        assert caplog.records == []

    def test_a_resolved_params_record_stays_hermetic(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        params = LoadParams(
            env="dev",
            env_dir=tmp_path,
            override=False,
            read_dotfiles=False,
            read_environ=True,
            load_local=True,
        )
        monkeypatch.setenv("ENV", "../bad")
        monkeypatch.setenv("DOTENV_DIR", "/hostile-nonexistent")
        monkeypatch.setenv("DOTENV_OVERRIDE", "not-a-bool")
        monkeypatch.setenv("DOTENV_LOAD_LOCAL", "not-a-bool")

        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            result = EnvMapConfig.load_field(
                "log_level", params=params, environ={"LFEM_LOG_LEVEL": "from-mapping"}
            )

        assert result == "from-mapping"
        assert caplog.records == []

    def test_read_dotfiles_false_without_environ_still_resolves_ambient_knobs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".env").write_text("LFH_DATA_DIR=var/dotfile\n")
        monkeypatch.setenv("DOTENV_DIR", str(tmp_path))
        monkeypatch.setenv("DOTENV_READ_ENVIRON", "false")
        monkeypatch.setenv("LFH_DATA_DIR", "var/process")

        # Ambient DOTENV_DIR anchors the resolved env_dir and ambient
        # DOTENV_READ_ENVIRON=false excludes the process value, so the
        # default anchors to the ambient directory.
        assert SelectorConfig.load_field("data_dir", read_dotfiles=False) == (
            (tmp_path / "var/data").resolve()
        )

        # The ambient ENV knob is still consulted: an invalid one still fails.
        monkeypatch.setenv("ENV", "../bad")
        with pytest.raises(ValueError, match="Invalid environment name"):
            SelectorConfig.load_field("data_dir", read_dotfiles=False)

    @pytest.mark.parametrize(
        ("method_name", "expected"),
        [
            ("load_field", "from-dotfile"),
            ("load_field_with_source", ("from-dotfile", "dotenv")),
        ],
        ids=["load_field", "load_field_with_source"],
    )
    def test_environ_with_dotfiles_enabled_still_resolves_ambient_knobs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        method_name: str,
        expected: Any,
    ) -> None:
        (tmp_path / ".env").write_text("LFEM_LOG_LEVEL=from-dotfile\n")
        monkeypatch.setenv("DOTENV_DIR", str(tmp_path))
        monkeypatch.setenv("ENV", "dev")

        # The mapping supplies nothing, so the cascade read from the ambient
        # DOTENV_DIR wins — ambient knobs still steer this shape.
        assert getattr(EnvMapConfig, method_name)("log_level", environ={}) == expected

        # An ambient invalid ENV still fails: dotfiles enabled is not hermetic.
        monkeypatch.setenv("ENV", "../bad")
        with pytest.raises(ValueError, match="Invalid environment name"):
            getattr(EnvMapConfig, method_name)("log_level", environ={})

    @pytest.mark.parametrize("read_dotfiles", [None, True], ids=["default", "explicit"])
    def test_ambient_selector_still_chooses_the_cascade_with_dotfiles_enabled(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        read_dotfiles: bool | None,
    ) -> None:
        (tmp_path / ".env.dev").write_text("LFH_LOG_LEVEL=from-dev\n")
        (tmp_path / ".env.prod").write_text("LFH_LOG_LEVEL=from-prod\n")
        monkeypatch.setenv("LFH_SELECTOR", "prod")
        monkeypatch.setenv("ENV", "dev")

        assert SelectorConfig.load_field_with_source(
            "log_level", env_dir=tmp_path, read_dotfiles=read_dotfiles, environ={}
        ) == ("from-prod", "dotenv")

    @pytest.mark.parametrize(
        ("method_name", "expected"),
        [
            ("load_field", "from-dotfile"),
            ("load_field_with_source", ("from-dotfile", "dotenv")),
        ],
        ids=["load_field", "load_field_with_source"],
    )
    def test_ambient_override_still_promotes_dotfiles_over_the_mapping(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        method_name: str,
        expected: Any,
    ) -> None:
        (tmp_path / ".env").write_text("LFEM_LOG_LEVEL=from-dotfile\n")
        monkeypatch.setenv("DOTENV_OVERRIDE", "true")

        result = getattr(EnvMapConfig, method_name)(
            "log_level", env_dir=tmp_path, environ={"LFEM_LOG_LEVEL": "from-mapping"}
        )

        assert result == expected

    def test_ambient_load_local_still_controls_the_cascade_with_dotfiles_enabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".env").write_text("LFEM_LOG_LEVEL=from-base\n")
        (tmp_path / ".env.local").write_text("LFEM_LOG_LEVEL=from-local\n")
        monkeypatch.setenv("DOTENV_LOAD_LOCAL", "false")

        assert EnvMapConfig.load_field_with_source("log_level", env_dir=tmp_path, environ={}) == (
            "from-base",
            "dotenv",
        )

    def test_an_ambient_dotfile_opt_out_does_not_activate_the_hermetic_branch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ambient `DOTENV_READ_DOTFILES=false` never counts as `read_dotfiles=False`."""
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "false")
        monkeypatch.setenv("ENV", "../bad")

        with pytest.raises(ValueError, match="Invalid environment name"):
            EnvMapConfig.load_field("log_level", environ={"LFEM_LOG_LEVEL": "from-mapping"})


class TestValidation:
    """`validate` gates built-in constraints; hooks and coercion always run."""

    def test_constraints_run_by_default(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("LFD_PORT=70000\n")

        with pytest.raises(ConstraintViolationError):
            App.load_field("db.port", env_dir=tmp_path, read_environ=False)

    def test_validate_false_skips_constraints(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("LFD_PORT=70000\n")

        field = App.load_field("db.port", env_dir=tmp_path, read_environ=False, validate=False)

        assert field == 70000

    def test_validate_false_still_coerces(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("LFD_PORT=not-a-port\n")

        with pytest.raises(TypeCoercionError):
            App.load_field("db.port", env_dir=tmp_path, read_environ=False, validate=False)

    def test_required_field_without_any_value_raises(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFREQ_"
            token: str = Field()

        with pytest.raises(MissingFieldError):
            Config.load_field("token", read_dotfiles=False, read_environ=False)

    @pytest.mark.parametrize(
        ("field_name", "raw_value", "expected"),
        [
            pytest.param("number", "   ", 5, id="scalar-whitespace-uses-default"),
            pytest.param("optional_number", "", None, id="optional-empty-is-none"),
            pytest.param("text", "", "", id="string-empty-is-preserved"),
        ],
    )
    def test_blank_values_match_a_full_load(
        self,
        monkeypatch: pytest.MonkeyPatch,
        field_name: str,
        raw_value: str,
        expected: object,
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFBLANK_"
            number: int = Field(default=5)
            optional_number: int | None = Field(default=6)
            text: str = Field(default="fallback")

        monkeypatch.setenv(f"LFBLANK_{field_name.upper()}", raw_value)

        assert Config.load_field(field_name, read_dotfiles=False) == expected
        assert getattr(Config.load(read_dotfiles=False), field_name) == expected

    def test_reject_blank_applies_to_a_single_field_lookup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFBLANKSTRICT_"
            token: str = Field(min_length=16, strip=False, reject_blank=True)

        monkeypatch.setenv("LFBLANKSTRICT_TOKEN", " " * 16)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_field("token", read_dotfiles=False)

        assert exc_info.value.constraint == "reject_blank=True"

        # `strip=False` keeps valid surrounding whitespace intact.
        monkeypatch.setenv("LFBLANKSTRICT_TOKEN", "  valid-token-value  ")
        assert Config.load_field("token", read_dotfiles=False) == "  valid-token-value  "

    def test_reject_blank_applies_to_load_field_with_source(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFBLANKSRC_"
            token: str = Field(min_length=16, strip=False, reject_blank=True)

        monkeypatch.setenv("LFBLANKSRC_TOKEN", "")

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_field_with_source("token", read_dotfiles=False)

        assert exc_info.value.constraint == "reject_blank=True"

        monkeypatch.setenv("LFBLANKSRC_TOKEN", "a-plain-token-value")
        assert Config.load_field_with_source("token", read_dotfiles=False) == (
            "a-plain-token-value",
            "environ",
        )

    def test_reject_blank_maps_an_empty_optional_value_to_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A non-explicitly-required `Optional` resolves empty to `None` first."""

        class Config(DotEnvConfig):
            env_prefix = "LFBLANKOPT_"
            token: str | None = Field(default="fallback", reject_blank=True)

        monkeypatch.setenv("LFBLANKOPT_TOKEN", "")

        assert Config.load_field("token", read_dotfiles=False) is None

    def test_decorator_hooks_run_with_validate_false(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFHOOK_"
            level: str = Field(min_length=50)

            @field_validator("level", mode="before")
            def upper(self, value: str, ctx: ValidatorContext) -> str:
                return value.upper()

            @field_validator("level")
            def suffix(self, value: str, ctx: ValidatorContext) -> str:
                return f"{value}-after"

        (tmp_path / ".env").write_text("LFHOOK_LEVEL=abc\n")

        field = Config.load_field("level", env_dir=tmp_path, read_environ=False, validate=False)

        assert field == "ABC-after"

    def test_inline_validator_runs(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFINLINE_"
            code: str = Field(validator=_remove_bang)

        (tmp_path / ".env").write_text("LFINLINE_CODE=abc\n")

        assert Config.load_field("code", env_dir=tmp_path, read_environ=False) == "abc!"

    def test_string_default_template_resolves(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFTMPL_"
            api_url: str = Field(default="${LF_TMPL_BASE}/api")

        (tmp_path / ".env").write_text("LF_TMPL_BASE=http://files.internal\n")

        assert (
            Config.load_field("api_url", env_dir=tmp_path, read_environ=False)
            == "http://files.internal/api"
        )


class TestValidatorReceiverBinding:
    """A nested leaf's hook binds the section that declares it, not the root."""

    def test_instance_bound_hook_receives_the_owning_section(self) -> None:
        receivers: list[Any] = []

        class Section(DotEnvConfig):
            env_prefix = "LFN_SECTION_"
            port: int = Field(default=10)

            @field_validator("port")
            def record_and_scale(self, value: int, ctx: ValidatorContext) -> int:
                receivers.append(self)
                return value * 3

        class Root(DotEnvConfig):
            env_prefix = "LFN_"
            section: Section = Field(default_factory=Section)

        assert Root.load_field("section.port", read_dotfiles=False) == 30
        assert len(receivers) == 1
        assert isinstance(receivers[0], Section)

    def test_classmethod_hook_receives_the_owning_section_class(self) -> None:
        receivers: list[Any] = []

        class Section(DotEnvConfig):
            env_prefix = "LFN_SECTION_"
            label: str = Field(default="a")

            @field_validator("label")
            @classmethod
            def record_and_upper(cls, value: str, ctx: ValidatorContext) -> str:
                receivers.append(cls)
                return value.upper()

        class Root(DotEnvConfig):
            env_prefix = "LFN_"
            section: Section = Field(default_factory=Section)

        assert Root.load_field("section.label", read_dotfiles=False) == "A"
        assert receivers == [Section]

    def test_hook_sees_a_bare_section_instance(self, monkeypatch: pytest.MonkeyPatch) -> None:
        observed: list[str | None] = []

        class Section(DotEnvConfig):
            env_prefix = "LFN_SECTION_"
            host: str = Field(default="localhost")
            port: int = Field(default=10)

            @field_validator("port")
            def record_host(self, value: int, ctx: ValidatorContext) -> int:
                observed.append(self.host)
                return value

        class Root(DotEnvConfig):
            env_prefix = "LFN_"
            section: Section = Field(default_factory=Section)

        # The sibling is set in the environment, so a load that resolved it
        # would make the hook observe "db.internal"; a bare section leaves it
        # unset.
        monkeypatch.setenv("LFN_SECTION_HOST", "db.internal")

        assert Root.load_field("section.port", read_dotfiles=False) == 10
        assert observed == [None]

    def test_staticmethod_hook_runs(self) -> None:
        class Section(DotEnvConfig):
            env_prefix = "LFN_SECTION_"
            label: str = Field(default="a")

            @field_validator("label")
            @staticmethod
            def upper(value: str, ctx: ValidatorContext) -> str:
                return value.upper()

        class Root(DotEnvConfig):
            env_prefix = "LFN_"
            section: Section = Field(default_factory=Section)

        assert Root.load_field("section.label", read_dotfiles=False) == "A"


class TestSensitiveDiagnostics:
    """Sensitive values stay masked and detached, exactly as in a full load."""

    def test_secret_constraint_failure_is_masked_and_detached(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFSEC_"
            password: SecretStr = Field(min_length=64)

        (tmp_path / ".env").write_text("LFSEC_PASSWORD=hunter2-short\n")

        try:
            raise RuntimeError("ambient caller failure")
        except RuntimeError:
            with pytest.raises(ConstraintViolationError) as exc_info:
                Config.load_field("password", env_dir=tmp_path, read_environ=False)

        err = exc_info.value
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2-short")

    def test_blank_secret_constraint_failure_is_masked_and_detached(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFSEC_"
            password: SecretStr = Field(min_length=64, strip=False, reject_blank=True)

        monkeypatch.setenv("LFSEC_PASSWORD", "\t\n")
        try:
            raise RuntimeError("ambient caller failure")
        except RuntimeError:
            with pytest.raises(ConstraintViolationError) as exc_info:
                Config.load_field("password", read_dotfiles=False)

        err = exc_info.value
        assert err.constraint == "reject_blank=True"
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "\t\n")

    def test_sensitive_validator_failure_is_masked_and_detached(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            token: SecretStr = Field()

            @field_validator("token")
            def reject(self, value: SecretStr, ctx: ValidatorContext) -> SecretStr:
                raise ValueError(f"rejected {value.get_secret_value()}")

        monkeypatch.setenv("TOKEN", "hunter2-validator")
        try:
            raise RuntimeError("ambient hunter2-context")
        except RuntimeError:
            with pytest.raises(ConstraintViolationError) as exc_info:
                Config.load_field("token", read_dotfiles=False)

        err = exc_info.value
        assert err.__cause__ is None
        assert err.__context__ is None
        assert_secret_absent_from_chain(err, "hunter2-validator", "hunter2-context")

    def test_sensitive_validator_can_supply_a_curated_safe_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def reject_weak(value: SecretStr, ctx: ValidatorContext) -> SecretStr:
            raise ConstraintViolationError(
                field_name="token",
                value=None,
                constraint="strength",
                error_msg="token is too weak",
                safe_message=True,
            )

        class Config(DotEnvConfig):
            token: SecretStr = Field(validator=reject_weak)

        monkeypatch.setenv("TOKEN", "hunter2-weak")
        with pytest.raises(ConstraintViolationError, match="token is too weak") as exc_info:
            Config.load_field("token", read_dotfiles=False)

        assert exc_info.value.error_msg == "token is too weak"
        assert_secret_absent_from_chain(exc_info.value, "hunter2-weak")

    def test_dsn_coercion_failure_is_masked(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFSEC_"
            dsn: PostgresDsn = Field()

        (tmp_path / ".env").write_text("LFSEC_DSN=not-a-postgres-dsn\n")

        with pytest.raises(TypeCoercionError) as exc_info:
            Config.load_field("dsn", env_dir=tmp_path, read_environ=False)

        assert_secret_absent_from_chain(exc_info.value, "not-a-postgres-dsn")

    def test_sensitive_collection_constraint_is_masked(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFSEC_"
            tokens: list[SecretStr] = Field(min_items=5)

        (tmp_path / ".env").write_text("LFSEC_TOKENS=hunter2-one,hunter2-two\n")

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_field("tokens", env_dir=tmp_path, read_environ=False)

        err = exc_info.value
        assert err.__cause__ is None
        assert_secret_absent_from_chain(err, "hunter2-one", "hunter2-two")

    def test_sensitive_flag_masks_a_plain_string_field(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFSEC_"
            token: str = Field(sensitive=True, min_length=64)

        (tmp_path / ".env").write_text("LFSEC_TOKEN=hunter2-plain\n")

        with pytest.raises(ConstraintViolationError) as exc_info:
            Config.load_field("token", env_dir=tmp_path, read_environ=False)

        assert_secret_absent_from_chain(exc_info.value, "hunter2-plain")

    def test_validator_multiple_validation_errors_detaches_ambient_context(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFSEC_"
            value: str = Field(default="ok")

            @field_validator("value")
            def report_several(self, value: str, ctx: ValidatorContext) -> str:
                if value == "multi":
                    raise MultipleValidationErrors(
                        [
                            ConstraintViolationError(
                                field_name="value",
                                value=SecretStr("hunter2-inner"),
                                constraint="custom",
                                error_msg="masked",
                            ),
                            ValidationError(field_name="value", value=value, error_msg="second"),
                        ]
                    )
                if value == "single":
                    raise MultipleValidationErrors(
                        [
                            ConstraintViolationError(
                                field_name="value",
                                value=SecretStr("hunter2-single"),
                                constraint="custom",
                                error_msg="masked single",
                            )
                        ]
                    )
                if value == "empty":
                    raise MultipleValidationErrors([])
                return value

        try:
            raise RuntimeError("ambient hunter2-context")
        except RuntimeError:
            with pytest.raises(MultipleValidationErrors) as multi_info:
                Config.load_field("value", read_dotfiles=False, environ={"LFSEC_VALUE": "multi"})
            with pytest.raises(ConstraintViolationError, match="masked single") as single_info:
                Config.load_field("value", read_dotfiles=False, environ={"LFSEC_VALUE": "single"})
            with pytest.raises(MultipleValidationErrors) as empty_info:
                Config.load_field("value", read_dotfiles=False, environ={"LFSEC_VALUE": "empty"})

        err = multi_info.value
        assert err.__cause__ is None
        assert err.__context__ is None
        assert all(item.__context__ is None for item in err.errors)
        assert_secret_absent_from_chain(err, "hunter2-inner", "hunter2-context")

        single_err = single_info.value
        assert single_err.__cause__ is None
        assert single_err.__context__ is None
        assert_secret_absent_from_chain(single_err, "hunter2-single", "hunter2-context")

        assert empty_info.value.errors == []

    @pytest.mark.parametrize("method_name", ["load_field", "load_field_with_source"])
    def test_nested_sensitive_section_masks_every_leaf_failure(self, method_name: str) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "LFNS_CREDS_"
            port: int = Field(default=1)
            limit: int = Field(default=100, ge=10)
            token: str = Field(default="hunter2-rejected")

            @field_validator("token")
            def reject(self, value: str, ctx: ValidatorContext) -> str:
                raise ValueError(f"rejected {value}")

        class App(DotEnvConfig):
            creds: Creds = Field(default_factory=Creds, sensitive=True)
            public_creds: Creds = Field(default_factory=Creds)

        load = getattr(App, method_name)
        for field_name, environ, error_type in [
            ("creds.port", {"LFNS_CREDS_PORT": "hunter2-coercion"}, TypeCoercionError),
            ("creds.limit", {"LFNS_CREDS_LIMIT": "5"}, ConstraintViolationError),
            ("creds.token", {}, ConstraintViolationError),
        ]:
            with pytest.raises(error_type) as exc_info:
                load(field_name, read_dotfiles=False, environ=environ)

            assert exc_info.value.value == "**********"
            assert exc_info.value.__cause__ is None
            assert exc_info.value.__context__ is None
            assert_secret_absent_from_chain(exc_info.value, "hunter2-coercion", "hunter2-rejected")

        # The same section mounted publicly stays diagnosable.
        with pytest.raises(TypeCoercionError) as exc_info:
            load(
                "public_creds.port",
                read_dotfiles=False,
                environ={"LFNS_CREDS_PORT": "hunter2-public"},
            )
        assert "hunter2-public" in str(exc_info.value)

        # Loading the shared section directly remains equally diagnosable.
        standalone_load = getattr(Creds, method_name)
        with pytest.raises(TypeCoercionError) as exc_info:
            standalone_load(
                "port",
                read_dotfiles=False,
                environ={"LFNS_CREDS_PORT": "hunter2-standalone"},
            )
        assert "hunter2-standalone" in str(exc_info.value)


class TestAssembledLeafParity:
    """`load_field()` matches `load()` for every leaf of one assembled schema.

    The schema carries the pieces the cross-slice contract needs at once: an
    `env_selector_var`-chosen `.env` cascade over three layers, the process
    environment, `SectionPolicies` (`strip_strings`) inherited by nested
    sections, a required field only `load()` needs, `extra_policy="forbid"`,
    and `SecretStr` / `PostgresDsn` / `Path` leaves.
    """

    @staticmethod
    def _write_cascade(tmp_path: Path) -> None:
        """Layer the cascade so every leaf wins from a different place."""
        (tmp_path / ".env").write_text("STACK_DB_HOST=  base-host  \n")
        (tmp_path / ".env.dev").write_text(
            "STACK_DATABASE_URL=postgresql://stack:s3cr3t@db.example.com:5432/app\n"
            "STACK_DB_PORT=6500\n"
        )
        (tmp_path / ".env.dev.local").write_text("STACK_AUTH_TOKEN=  local-secret  \n")

    @staticmethod
    def _seed_environ(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("STACK_ENV", "dev")
        # Padded on purpose: the inherited strip policy must apply identically
        # to both entry points.
        monkeypatch.setenv("STACK_DB_HOST", "  env-host  ")

    def test_every_leaf_matches_a_full_load(self, tmp_path: Path, monkeypatch) -> None:
        self._write_cascade(tmp_path)
        self._seed_environ(monkeypatch)

        loaded = StackRoot.load(env_dir=tmp_path)

        for spec in StackRoot.iter_fields(recursive=True):
            assert StackRoot.load_field(spec.dotted_name, env_dir=tmp_path) == _leaf_value(
                loaded, spec.dotted_name
            ), spec.dotted_name

    def test_each_leaf_resolves_from_the_layer_the_full_load_reports(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        self._write_cascade(tmp_path)
        self._seed_environ(monkeypatch)

        loaded = StackRoot.load(env_dir=tmp_path)

        # The cascade supplies each leaf from a different layer: the process
        # environment beats `.env` by default, the selector-chosen `.env.dev`
        # beats the base `.env`, and `.env.dev.local` beats both. The inherited
        # strip policy strips the padded values on every path.
        assert loaded.db.host == "env-host"
        assert loaded.db.port == 6500
        assert loaded.database_url.host == "db.example.com"
        assert loaded.auth.token.get_secret_value() == "local-secret"
        assert loaded.service_name == "stack"
        assert loaded.data_dir == Path("/var/lib/stack").resolve()

        assert StackRoot.load_field("db.host", env_dir=tmp_path) == "env-host"
        assert StackRoot.load_field("db.port", env_dir=tmp_path) == 6500
        assert StackRoot.load_field("database_url", env_dir=tmp_path) == loaded.database_url
        assert StackRoot.load_field("auth.token", env_dir=tmp_path).get_secret_value() == (
            "local-secret"
        )
        assert StackRoot.load_field("service_name", env_dir=tmp_path) == "stack"
        assert (
            StackRoot.load_field("data_dir", env_dir=tmp_path) == Path("/var/lib/stack").resolve()
        )

    def test_load_field_stays_isolated_from_whole_config_side_effects(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        _stack_post_load_calls.clear()
        self._seed_environ(monkeypatch)

        # The required DSN is missing and an unknown variable is present, so a
        # whole-config load fails twice over; the single field does not care.
        (tmp_path / ".env").write_text("STACK_DB_HOST=base-host\n")
        with pytest.raises(MissingFieldError):
            StackRoot.load(env_dir=tmp_path)

        monkeypatch.setenv("STACK_DATABASE_URL", "postgresql://stack@db/app")
        monkeypatch.setenv("STACK_UNKNOWN", "1")
        with pytest.raises(UnknownFieldError):
            StackRoot.load(env_dir=tmp_path)

        assert _stack_post_load_calls == []

        assert StackRoot.load_field("db.port", env_dir=tmp_path) == 5432
        assert StackRoot.load_field("service_name", env_dir=tmp_path) == "stack"
        assert _stack_post_load_calls == []


class TestLoadFieldMultiAliasOptionalAndPolicies:
    """`load_field()` honours multi-alias fallback, optional nested sections,
    inherited finiteness policies, and case-insensitive canonicalization."""

    def test_multi_alias_fallback_honours_layer_precedence_and_reports_matched_alias(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        observed: list[str] = []

        def record_ctx(value: int, ctx: ValidatorContext) -> int:
            observed.append(ctx.env_var_name)
            return value

        class AliasConfig(DotEnvConfig):
            required_other: str = Field()
            port: int = Field(
                alias=["LFD_NEW_PORT", "LFD_OLD_PORT"],
                ge=1,
                validator=record_ctx,
            )

        (tmp_path / ".env").write_text("LFD_NEW_PORT=8080\n")
        monkeypatch.setenv("LFD_OLD_PORT", "9090")

        # Source-layer-first: os.environ fallback beats .env primary when override=False.
        assert AliasConfig.load_field("port", env_dir=tmp_path, load_local=False) == 9090
        assert observed[-1] == "LFD_OLD_PORT"

        # override=True flips layer priority: .env fallback beats os.environ primary.
        monkeypatch.delenv("LFD_OLD_PORT")
        monkeypatch.setenv("LFD_NEW_PORT", "7070")
        (tmp_path / ".env").write_text("LFD_OLD_PORT=6060\n")
        assert (
            AliasConfig.load_field("port", env_dir=tmp_path, override=True, load_local=False)
            == 6060
        )
        assert observed[-1] == "LFD_OLD_PORT"

        # Validation error reports the actual matched fallback alias.
        (tmp_path / ".env").write_text("LFD_OLD_PORT=0\n")
        with pytest.raises(ConstraintViolationError) as exc_info:
            AliasConfig.load_field("port", env_dir=tmp_path, override=True, load_local=False)
        assert exc_info.value.env_var_name == "LFD_OLD_PORT"

        # Passing a fallback alias as field_name fails fast with an actionable ValueError.
        with pytest.raises(ValueError, match=r"LFD_OLD_PORT.*port"):
            AliasConfig.load_field("LFD_OLD_PORT", env_dir=tmp_path / "does-not-exist")

    def test_optional_nested_section_leaf_loads_and_section_container_fails_before_io(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class OptBackend(DotEnvConfig):
            env_prefix = "LFD_OPT_"
            host: str = Field()
            secret_token: str = Field()  # required sibling left unset
            ratio: float = Field(default=1.0)

        class OptApp(DotEnvConfig):
            env_prefix = "LFD_APP_"
            strip_strings = True
            allow_non_finite = False
            root_required: str = Field()  # required root leaf left unset
            backend: OptBackend | None = Field(default=None)

        monkeypatch.setenv("LFD_OPT_HOST", "  db.internal  ")
        assert OptApp.load_field("backend.host", read_dotfiles=False) == "db.internal"

        # Inherited allow_non_finite=False applies to the optional section's leaf.
        monkeypatch.setenv("LFD_OPT_RATIO", "nan")
        with pytest.raises(ConstraintViolationError) as exc_info:
            OptApp.load_field("backend.ratio", read_dotfiles=False)
        assert exc_info.value.constraint == "finite"

        # Passing the optional section container name fails fast before dotfile I/O.
        with pytest.raises(ValueError, match=r"nested config section.*backend\.host"):
            OptApp.load_field("backend", env_dir=tmp_path / "missing-dir")

    def test_inactive_optional_nested_section_leaves_resolve_without_activation_check(
        self,
    ) -> None:
        """load_field() is leaf-only: it resolves leaves of an inactive optional section as if active."""

        class OptBackend(DotEnvConfig):
            env_prefix = "LFD_INACT_"
            host: str = Field()
            port: int = Field(default=5432)

        class OptApp(DotEnvConfig):
            env_prefix = "LFD_INACT_APP_"
            backend: OptBackend | None = Field(default=None)

        # Full load leaves the section inactive (None) when no leaf is set.
        full = OptApp.load(read_dotfiles=False, read_environ=False)
        assert full.backend is None

        # load_field() does not evaluate section activation: a defaulted leaf
        # returns its default and a required leaf raises MissingFieldError.
        assert OptApp.load_field("backend.port", read_dotfiles=False, read_environ=False) == 5432
        with pytest.raises(MissingFieldError) as exc_info:
            OptApp.load_field("backend.host", read_dotfiles=False, read_environ=False)
        assert exc_info.value.env_var_name == "LFD_INACT_HOST"

    def test_case_insensitive_canonicalization_in_load_field(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class ModeConfig(DotEnvConfig):
            env_prefix = "LFD_CASE_"
            mode: Literal["PROD", "DEV"] = Field(default="DEV", case_sensitive=False)
            tier: str = Field(default="FREE", choices=["FREE", "PRO"], case_sensitive=False)

        monkeypatch.setenv("LFD_CASE_MODE", "prod")
        monkeypatch.setenv("LFD_CASE_TIER", "pro")

        assert ModeConfig.load_field("mode", read_dotfiles=False) == "PROD"
        assert ModeConfig.load_field("tier", read_dotfiles=False) == "PRO"
        assert ModeConfig.load_field("tier", read_dotfiles=False, validate=False) == "PRO"


class DeclaredBlank(StrEnum):
    """An ``Enum`` that declares its own blank member, for blank-value provenance."""

    empty = ""
    active = "active"


class SnapshotCache(DotEnvConfig):
    env_prefix = "LSNAP_CACHE_"
    host: str = Field(default="localhost")
    port: int = Field(default=6379, ge=1, le=65535)


class SnapshotRoot(DotEnvConfig):
    """Assembled schema for the single-snapshot workflow test.

    Carries the pieces the combined contract needs at once: an
    `env_selector_var`-chosen cascade over three layers, the process
    environment, a nested section, a required leaf, and a defaulted leaf no
    external source supplies (so `require_explicit` has something to reject).
    """

    env_prefix = "LSNAP_"
    env_selector_var = "LSNAP_ENV"
    service: str = Field()
    workers: int = Field(default=2, ge=1)
    region: str = Field(default="us-east")
    feature_flag: bool = Field(default=False)
    cache: SnapshotCache = Field(default_factory=SnapshotCache)


def _write_snapshot_cascade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Layer the cascade so each leaf wins from a different place."""
    (tmp_path / ".env").write_text(
        "LSNAP_SERVICE=file-service\nLSNAP_WORKERS=6\nLSNAP_CACHE_HOST=file-host\n"
    )
    (tmp_path / ".env.prod").write_text("LSNAP_CACHE_PORT=6400\n")
    (tmp_path / ".env.prod.local").write_text("LSNAP_WORKERS=7\n")
    monkeypatch.setenv("LSNAP_ENV", "prod")
    monkeypatch.setenv("LSNAP_SERVICE", "env-service")
    monkeypatch.setenv("LSNAP_WORKERS", "9")
    monkeypatch.setenv("LSNAP_FEATURE_FLAG", "true")
    monkeypatch.setenv("LSNAP_CACHE_HOST", "env-host")
    monkeypatch.setenv("LSNAP_CACHE_PORT", "6000")


def _expected_snapshot_sources(dotfiles_enabled: bool) -> dict[str, FieldSource]:
    """The source each leaf must report, given whether the cascade is read."""
    external: FieldSource = "dotenv" if dotfiles_enabled else "environ"
    return {
        "service": external,
        "workers": external,
        "region": "default",
        "feature_flag": "environ",
        "cache.host": external,
        "cache.port": external,
    }


class TestAssembledSnapshotWorkflow:
    """The documented single-snapshot workflow, end to end, with provenance.

    Resolves the knobs once, reads the cascade once, then serves value,
    provenance, and `require_explicit` lookups from that one snapshot — under
    both ambient states of `DOTENV_READ_DOTFILES`, verifying parity both with
    a populated cascade layer and with the empty snapshot `read_env_files()`
    returns when dotfile reading is disabled.
    """

    @pytest.mark.parametrize("dotfiles_enabled", [True, False], ids=["dotfiles-on", "dotfiles-off"])
    def test_snapshot_workflow_matches_a_full_load_without_repeat_io(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dotfiles_enabled: bool
    ) -> None:
        _write_snapshot_cascade(tmp_path, monkeypatch)
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "true" if dotfiles_enabled else "false")

        params = resolve_load_params(
            env_dir=tmp_path, override=True, env_selector_var=SnapshotRoot.env_selector_var
        )
        layer = read_env_files(params=params)
        loaded = SnapshotRoot.load(env_dir=tmp_path, override=True)

        def _unexpected_filesystem_access(*args: object, **kwargs: object) -> bool:
            raise AssertionError("Unexpected filesystem access after the snapshot was read")

        # From here on the cascade must never be re-inspected or re-read.
        for method_name in ("is_dir", "exists", "is_file", "is_fifo", "read_text"):
            monkeypatch.setattr(Path, method_name, _unexpected_filesystem_access)

        sources: dict[str, FieldSource] = {}
        for spec in SnapshotRoot.iter_fields(recursive=True):
            expected_value = _leaf_value(loaded, spec.dotted_name)

            assert (
                SnapshotRoot.load_field(spec.dotted_name, params=params, dotenv_layer=layer)
                == expected_value
            )
            value, source = SnapshotRoot.load_field_with_source(
                spec.dotted_name, params=params, dotenv_layer=layer
            )
            assert (value, source) == (expected_value, _leaf_source(loaded, spec.dotted_name))
            sources[spec.dotted_name] = source

            if source == "default":
                with pytest.raises(MissingFieldError):
                    SnapshotRoot.load_field_with_source(
                        spec.dotted_name,
                        params=params,
                        dotenv_layer=layer,
                        require_explicit=True,
                    )
                with pytest.raises(MissingFieldError):
                    SnapshotRoot.load_field(
                        spec.dotted_name,
                        params=params,
                        dotenv_layer=layer,
                        require_explicit=True,
                    )
            else:
                assert (
                    SnapshotRoot.load_field(
                        spec.dotted_name,
                        params=params,
                        dotenv_layer=layer,
                        require_explicit=True,
                    )
                    == expected_value
                )

        assert sources == _expected_snapshot_sources(dotfiles_enabled)


class TestFieldSourceProvenance:
    """`load_field_with_source()` reports the layer that supplied the value."""

    def test_external_layers_report_their_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LF_LOG_LEVEL", "from-environ")
        (tmp_path / ".env").write_text("LFD_PORT=6543\nLFC_URL=redis://cache:6379\n")

        assert App.load_field_with_source("log_level", env_dir=tmp_path) == (
            "from-environ",
            "environ",
        )
        assert App.load_field_with_source("db.port", env_dir=tmp_path) == (6543, "dotenv")
        assert App.load_field_with_source("cluster.cache.url", env_dir=tmp_path) == (
            "redis://cache:6379",
            "dotenv",
        )

    def test_unset_default_reports_the_default_source(self) -> None:
        assert App.load_field_with_source("log_level", read_dotfiles=False, read_environ=False) == (
            "INFO",
            "default",
        )

    def test_multi_alias_fallback_reports_the_winning_layer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class AliasConfig(DotEnvConfig):
            env_prefix = "LFA_"
            port: int = Field(default=8000, alias=["LFA_PORT", "LFA_LEGACY_PORT"])

        monkeypatch.setenv("LFA_LEGACY_PORT", "9090")
        (tmp_path / ".env").write_text("LFA_PORT=8080\n")

        assert AliasConfig.load_field_with_source("port", env_dir=tmp_path) == (9090, "environ")

        monkeypatch.delenv("LFA_LEGACY_PORT")
        assert AliasConfig.load_field_with_source("port", env_dir=tmp_path) == (8080, "dotenv")

    def test_blank_dotfile_values_match_the_full_load_sources(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFSRC_"
            number: int = Field(default=5)
            optional_number: int | None = Field(default=6)
            text: str = Field(default="fallback")
            items: list[int] = Field(default_factory=lambda: [1])
            choice: Literal["", "set"] = Field(default="set")

        (tmp_path / ".env").write_text(
            "LFSRC_NUMBER=\nLFSRC_OPTIONAL_NUMBER=\nLFSRC_TEXT=\nLFSRC_ITEMS=\nLFSRC_CHOICE=\n"
        )
        loaded = Config.load(env_dir=tmp_path, read_environ=False)

        for spec in Config.iter_fields():
            value, source = Config.load_field_with_source(
                spec.dotted_name, env_dir=tmp_path, read_environ=False
            )
            assert (value, source) == (
                getattr(loaded, spec.field_name),
                loaded.field_sources[spec.field_name],
            ), spec.dotted_name

        # The blank scalar falls back to its default while every blank value
        # that is itself the configured value keeps its external provenance.
        assert dict(loaded.field_sources) == {
            "number": "default",
            "optional_number": "dotenv",
            "text": "dotenv",
            "items": "dotenv",
            "choice": "dotenv",
        }


class TestRequireExplicit:
    """`require_explicit=True` refuses a value that is the field's own default."""

    @pytest.mark.parametrize("raw_value", [None, ""], ids=["unset", "blank-fallback"])
    def test_default_fallback_raises_with_the_primary_alias(
        self, monkeypatch: pytest.MonkeyPatch, raw_value: str | None
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            port: int = Field(default=8000, alias=["LFRE_PORT", "LFRE_LEGACY_PORT"])

        if raw_value is not None:
            monkeypatch.setenv("LFRE_PORT", raw_value)

        with pytest.raises(MissingFieldError) as exc_info:
            Config.load_field("port", read_dotfiles=False, require_explicit=True)

        err = exc_info.value
        assert err.field_name == "port"
        assert err.env_var_name == "LFRE_PORT"
        assert err.fallback_env_var_names == ("LFRE_LEGACY_PORT",)

    @pytest.mark.parametrize("raw_value", [None, ""], ids=["unset", "blank-fallback"])
    def test_default_factory_is_never_invoked(
        self, monkeypatch: pytest.MonkeyPatch, raw_value: str | None
    ) -> None:
        created: list[int] = []

        def build() -> int:
            created.append(1)
            return 1

        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            number: int = Field(default_factory=build)

        if raw_value is not None:
            monkeypatch.setenv("LFRE_NUMBER", raw_value)

        with pytest.raises(MissingFieldError):
            Config.load_field("number", read_dotfiles=False, require_explicit=True)
        assert created == []

        # The unguarded lookup does build it, which is what the rule rejects.
        assert Config.load_field("number", read_dotfiles=False) == 1
        assert created == [1]

    @pytest.mark.parametrize("method_name", ["load_field", "load_field_with_source"])
    def test_blank_dotfile_fallback_does_not_invoke_default_factory(
        self, tmp_path: Path, method_name: str
    ) -> None:
        created: list[int] = []

        def build() -> int:
            created.append(1)
            return 1

        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            number: int = Field(default_factory=build)

        layer = DotenvLayer(
            values={"LFRE_NUMBER": ""},
            base_dir=tmp_path,
            files=(),
            raw_values={"LFRE_NUMBER": ""},
        )

        with pytest.raises(MissingFieldError):
            getattr(Config, method_name)(
                "number",
                dotenv_layer=layer,
                read_environ=False,
                require_explicit=True,
            )
        assert created == []

    @pytest.mark.parametrize("raw_value", [None, ""], ids=["unset", "blank-fallback"])
    def test_string_default_template_is_never_resolved(
        self, monkeypatch: pytest.MonkeyPatch, raw_value: str | None
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            port: int = Field(default="${LFRE_SECRET_PORT}")

        monkeypatch.setenv("LFRE_SECRET_PORT", "hunter2-not-a-port")
        if raw_value is not None:
            monkeypatch.setenv("LFRE_PORT", raw_value)

        # Unguarded, the template resolves and its value fails coercion.
        with pytest.raises(TypeCoercionError):
            Config.load_field("port", read_dotfiles=False)

        with pytest.raises(MissingFieldError) as exc_info:
            Config.load_field("port", read_dotfiles=False, require_explicit=True)
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize("raw_value", [None, ""], ids=["unset", "blank-fallback"])
    def test_default_validation_never_runs(
        self, monkeypatch: pytest.MonkeyPatch, raw_value: str | None
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            port: int = Field(default=0, ge=1)

        if raw_value is not None:
            monkeypatch.setenv("LFRE_PORT", raw_value)

        with pytest.raises(ConstraintViolationError):
            Config.load_field("port", read_dotfiles=False)
        with pytest.raises(MissingFieldError):
            Config.load_field("port", read_dotfiles=False, require_explicit=True)

    def test_external_layer_values_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            value: str = Field(default="fallback")

        monkeypatch.setenv("LFRE_VALUE", "from-environ")
        assert Config.load_field_with_source(
            "value", read_dotfiles=False, require_explicit=True
        ) == ("from-environ", "environ")

        (tmp_path / ".env").write_text("LFRE_VALUE=from-file\n")
        assert Config.load_field_with_source(
            "value", env_dir=tmp_path, read_environ=False, require_explicit=True
        ) == ("from-file", "dotenv")

    def test_blank_optional_value_is_an_external_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            number: int | None = Field(default=5)

        monkeypatch.setenv("LFRE_NUMBER", "")
        assert Config.load_field_with_source(
            "number", read_dotfiles=False, require_explicit=True
        ) == (None, "environ")
        assert Config.load_field("number", read_dotfiles=False, require_explicit=True) is None

        (tmp_path / ".env").write_text("LFRE_NUMBER=\n")
        assert Config.load_field_with_source(
            "number", env_dir=tmp_path, read_environ=False, require_explicit=True
        ) == (None, "dotenv")

    def test_blank_required_optional_value_still_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            number: int | None = Field(...)

        monkeypatch.setenv("LFRE_NUMBER", "")

        with pytest.raises(MissingFieldError):
            Config.load_field("number", read_dotfiles=False, require_explicit=True)

    def test_blank_string_is_an_external_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            text: str = Field(default="fallback")

        monkeypatch.setenv("LFRE_TEXT", "")

        assert Config.load_field_with_source(
            "text", read_dotfiles=False, require_explicit=True
        ) == (
            "",
            "environ",
        )

    def test_blank_collection_is_an_external_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            items: list[int] = Field(default_factory=lambda: [1])

        monkeypatch.setenv("LFRE_ITEMS", "")

        assert Config.load_field_with_source(
            "items", read_dotfiles=False, require_explicit=True
        ) == ([], "environ")

    def test_declared_blank_literal_member_is_an_external_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            choice: Literal["", "set"] = Field(default="set")

        monkeypatch.setenv("LFRE_CHOICE", "")

        assert Config.load_field_with_source(
            "choice", read_dotfiles=False, require_explicit=True
        ) == ("", "environ")

    def test_declared_blank_enum_member_is_an_external_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            mode: DeclaredBlank = Field(default=DeclaredBlank.active)

        monkeypatch.setenv("LFRE_MODE", "")

        assert Config.load_field_with_source(
            "mode", read_dotfiles=False, require_explicit=True
        ) == (DeclaredBlank.empty, "environ")

    @pytest.mark.parametrize(
        ("env_var", "raw_value", "field_name", "expected"),
        [
            pytest.param("LFRE_NUMBER", "", "number", 5, id="int-blank"),
            pytest.param("LFRE_NUMBER", "   ", "number", 5, id="int-whitespace"),
            pytest.param("LFRE_FLAG", "", "flag", True, id="bool-blank"),
        ],
    )
    def test_blank_fallback_to_a_default_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
        env_var: str,
        raw_value: str,
        field_name: str,
        expected: object,
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            number: int = Field(default=5)
            flag: bool = Field(default=True)

        monkeypatch.setenv(env_var, raw_value)

        with pytest.raises(MissingFieldError):
            Config.load_field(field_name, read_dotfiles=False, require_explicit=True)

        # Unguarded, the blank value falls back to the field default.
        assert getattr(Config.load(read_dotfiles=False), field_name) == expected

    @pytest.mark.parametrize(
        "field_name", ["path_value", "json_value"], ids=["path", "json-scalar"]
    )
    def test_blank_non_string_scalar_types_raise_before_default_resolution(
        self, monkeypatch: pytest.MonkeyPatch, field_name: str
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            path_value: Path = Field(default=Path("/tmp/default"))
            json_value: Json = Field(default={"configured": True})

        monkeypatch.setenv(f"LFRE_{field_name.upper()}", "")

        with pytest.raises(MissingFieldError):
            Config.load_field_with_source(field_name, read_dotfiles=False, require_explicit=True)

    def test_blank_json_collection_remains_an_external_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            value: Json[list] = Field(default_factory=lambda: [1])

        monkeypatch.setenv("LFRE_VALUE", "")

        assert Config.load_field_with_source(
            "value", read_dotfiles=False, require_explicit=True
        ) == ([], "environ")

    @pytest.mark.parametrize("raw_value", ["", "   "], ids=["blank", "whitespace"])
    @pytest.mark.parametrize(
        ("env_var", "field_name", "expected"),
        [
            pytest.param("LFRE_CHOICE", "choice", "a", id="literal"),
            pytest.param("LFRE_MODE", "mode", "active", id="enum"),
        ],
    )
    def test_unmatched_blank_literal_or_enum_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
        env_var: str,
        field_name: str,
        expected: str,
        raw_value: str,
    ) -> None:
        class Mode(StrEnum):
            active = "active"
            paused = "paused"

        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            choice: Literal["a", "b"] = Field(default="a")
            mode: Mode = Field(default=Mode.active)

        monkeypatch.setenv(env_var, raw_value)

        with pytest.raises(MissingFieldError):
            Config.load_field(field_name, read_dotfiles=False, require_explicit=True)

        assert getattr(Config.load(read_dotfiles=False), field_name) == expected

    @pytest.mark.parametrize("raw_value", [None, ""], ids=["unset", "blank-fallback"])
    def test_rule_stays_active_with_validate_false(
        self, monkeypatch: pytest.MonkeyPatch, raw_value: str | None
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFRE_"
            port: int = Field(default=8000)

        if raw_value is not None:
            monkeypatch.setenv("LFRE_PORT", raw_value)

        with pytest.raises(MissingFieldError):
            Config.load_field(
                "port",
                read_dotfiles=False,
                validate=False,
                require_explicit=True,
            )

    def test_optional_section_leaf_stays_leaf_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []

        class Section(DotEnvConfig):
            env_prefix = "LFRE_SECTION_"
            required_sibling: str = Field()
            port: int = Field(default=5432)

            def post_load(self) -> None:
                calls.append("section")

        class Root(DotEnvConfig):
            env_prefix = "LFRE_"
            backend: Section | None = Field(default=None)

            def post_load(self) -> None:
                calls.append("root")

        # The leaf's own default is the only value available, so the rule
        # rejects it; the section's required sibling is never consulted.
        with pytest.raises(MissingFieldError) as exc_info:
            Root.load_field(
                "backend.port",
                read_dotfiles=False,
                read_environ=False,
                require_explicit=True,
            )
        assert exc_info.value.env_var_name == "LFRE_SECTION_PORT"

        monkeypatch.setenv("LFRE_SECTION_PORT", "6543")
        assert Root.load_field_with_source(
            "backend.port", read_dotfiles=False, require_explicit=True
        ) == (6543, "environ")
        assert calls == []


class TestRequireExplicitBoundary:
    """The flag is checked at the boundary, before the schema walk or any I/O."""

    @pytest.mark.parametrize(
        "invalid",
        [1, 0, "true", None, {"port": "hunter2"}],
        ids=["int-one", "int-zero", "str", "none", "dict"],
    )
    def test_non_bool_require_explicit_reports_only_the_type(self, invalid: Any) -> None:
        with pytest.raises(TypeError) as exc_info:
            App.load_field("log_level", read_dotfiles=False, require_explicit=invalid)

        message = str(exc_info.value)
        assert "require_explicit must be a bool" in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_companion_method_shares_the_check(self) -> None:
        invalid: Any = "true"

        with pytest.raises(TypeError, match="require_explicit must be a bool"):
            App.load_field_with_source("log_level", read_dotfiles=False, require_explicit=invalid)

    def test_boundary_check_precedes_the_schema_walk_and_io(self, tmp_path: Path) -> None:
        invalid: Any = 1

        with pytest.raises(TypeError, match="require_explicit must be a bool"):
            App.load_field(
                "no_such_field",
                env_dir=tmp_path / "missing",
                require_explicit=invalid,
            )


class TestMethodAwarePathErrors:
    """A path error names the public method the caller actually used."""

    def test_companion_path_errors_name_the_called_method(self) -> None:
        with pytest.raises(ValueError) as section_info:
            App.load_field_with_source("db")
        assert "App.load_field_with_source() takes a leaf field path" in str(section_info.value)

        with pytest.raises(ValueError) as env_var_info:
            App.load_field_with_source("LF_LOG_LEVEL")
        assert "App.load_field_with_source() takes a Python field path" in str(env_var_info.value)

        with pytest.raises(ValueError) as unknown_info:
            App.load_field_with_source("missing")
        assert "App.load_field_with_source() found no leaf field path" in str(unknown_info.value)

    def test_fieldless_schema_error_names_the_called_method(self) -> None:
        class Empty(DotEnvConfig):
            env_prefix = "LFMW_"

        class Root(DotEnvConfig):
            env_prefix = "LFMW_"
            empty: Empty = Field(default_factory=Empty)

        with pytest.raises(ValueError) as exc_info:
            Root.load_field_with_source("missing")

        message = str(exc_info.value)
        assert "Root.load_field_with_source() found no leaf field path" in message
        assert "declares no leaf fields" in message

    def test_load_field_errors_keep_their_original_wording(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            App.load_field("db")

        message = str(exc_info.value)
        assert "App.load_field() takes a leaf field path" in message
        assert "load_field_with_source" not in message


class TestEnvDirPathAnchor:
    """A relative Path anchors to the resolved parameters, not a supplied layer."""

    def test_a_dotfile_value_anchors_to_the_requested_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("LFED_DATA_DIR=var/data\n")

        class Config(DotEnvConfig):
            env_prefix = "LFED_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        value = Config.load_field("data_dir", env_dir=tmp_path, read_environ=False)

        assert value == (tmp_path / "var/data").resolve()

    def test_a_supplied_layer_base_dir_does_not_override_the_env_dir(self, tmp_path: Path) -> None:
        """A snapshot may have been read elsewhere, so its base_dir is not the anchor."""
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()

        class Config(DotEnvConfig):
            env_prefix = "LFED_LAYER_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        layer = DotenvLayer(
            values={"LFED_LAYER_DATA_DIR": "var/data"},
            base_dir=elsewhere,
            files=(),
        )

        value = Config.load_field(
            "data_dir", env_dir=tmp_path, dotenv_layer=layer, read_environ=False
        )

        assert value == (tmp_path / "var/data").resolve()
        assert value != (elsewhere / "var/data").resolve()

    def test_a_recorded_params_env_dir_anchors_the_lookup(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("LFED_REC_DATA_DIR=var/data\n")

        class Config(DotEnvConfig):
            env_prefix = "LFED_REC_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        config = Config.load(env_dir=tmp_path, read_environ=False)
        params = config.loaded_with()

        value = Config.load_field("data_dir", params=params)

        assert value == (tmp_path / "var/data").resolve()

    def test_a_default_anchors_to_the_requested_env_dir(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "LFED_DEF_"
            data_dir: Path = Field(default=Path("var/default"), resolve_relative_to="env_dir")

        value = Config.load_field("data_dir", env_dir=tmp_path, read_dotfiles=False)

        assert value == (tmp_path / "var/default").resolve()

    def test_a_nested_leaf_anchors_to_the_requested_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("LFED_SEC_DATA_DIR=var/data\n")

        class Storage(DotEnvConfig):
            env_prefix = "LFED_SEC_"
            data_dir: Path = Field(resolve_relative_to="env_dir")

        class Config(DotEnvConfig):
            env_prefix = "LFED_ROOT_"
            storage: Storage = Field(default_factory=Storage)

        value = Config.load_field("storage.data_dir", env_dir=tmp_path, read_environ=False)

        assert value == (tmp_path / "var/data").resolve()


class TestLoadFieldNonBoolOptions:
    """Single-field entry points reject non-bool load options before schema walks or I/O."""

    @pytest.mark.parametrize("method_name", ["load_field", "load_field_with_source"])
    @pytest.mark.parametrize(
        "option_name",
        ["override", "read_dotfiles", "read_environ", "load_local", "validate"],
    )
    @pytest.mark.parametrize(
        "invalid",
        ["false", ["hunter2"]],
        ids=["str", "list"],
    )
    def test_rejects_non_bool_options_before_schema_walk_and_io(
        self, tmp_path: Path, method_name: str, option_name: str, invalid: Any
    ) -> None:
        method = getattr(App, method_name)
        kwargs: dict[str, Any] = {option_name: invalid, "env_dir": tmp_path / "missing"}

        with pytest.raises(TypeError) as exc_info:
            method("no_such_field", **kwargs)

        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize(
        "option_name",
        ["override", "read_dotfiles", "read_environ", "load_local", "validate"],
    )
    @pytest.mark.parametrize(
        "invalid",
        ["false", ["hunter2"]],
        ids=["str", "list"],
    )
    def test_rejects_non_bool_options_in_the_hermetic_branch(
        self, option_name: str, invalid: Any
    ) -> None:
        kwargs: dict[str, Any] = {
            "read_dotfiles": False,
            "environ": {},
            option_name: invalid,
        }

        with pytest.raises(TypeError) as exc_info:
            App.load_field("log_level", **kwargs)

        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_rejects_non_bool_read_dotfiles_before_dotenv_layer_promotion(
        self, tmp_path: Path
    ) -> None:
        layer = DotenvLayer(values={"LF_LOG_LEVEL": "DEBUG"}, base_dir=tmp_path, files=())
        invalid: Any = "false"

        with pytest.raises(TypeError, match="read_dotfiles must be a bool or None"):
            App.load_field("log_level", dotenv_layer=layer, read_dotfiles=invalid)

    def test_rejects_non_bool_read_environ_before_environ_promotion(self) -> None:
        invalid: Any = "false"

        with pytest.raises(TypeError, match="read_environ must be a bool or None"):
            App.load_field(
                "log_level",
                read_dotfiles=False,
                environ={},
                read_environ=invalid,
            )
