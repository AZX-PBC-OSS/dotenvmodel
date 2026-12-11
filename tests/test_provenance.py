"""Behavioural tests for load state and leaf-local value provenance.

Covers the public `is_loaded`, `field_sources`, and `fields_set` properties and
the `FieldSource` export: which layer supplied each leaf value, that the map is
leaf-local and read-only, and that it survives a pickle round trip. Reload
atomicity lives in `test_reload.py` and nested-section load state in
`test_nested_config.py`, next to the behaviour they exercise.
"""

import pickle
from enum import StrEnum
from functools import reduce
from pathlib import Path
from typing import Any, Literal, get_args

import pytest

import dotenvmodel
from dotenvmodel import DotEnvConfig, Field, FieldSource, ValidatorContext
from dotenvmodel.exceptions import ConstraintViolationError, MissingFieldError


class Section(DotEnvConfig):
    env_prefix = "APP_SECTION_"
    port: int = Field(default=10)
    host: str = Field(default="localhost")


class Root(DotEnvConfig):
    env_prefix = "APP_"
    name: str = Field(default="root")
    section: Section = Field(default_factory=Section)


class ObservedSection(DotEnvConfig):
    env_prefix = "OBS_SECTION_"
    port: int = Field(default=1)

    def post_load(self) -> None:
        self.seen_loaded = self.is_loaded
        self.seen_sources = dict(self.field_sources)
        self.seen_set = self.fields_set


class ObservedRoot(DotEnvConfig):
    env_prefix = "OBS_"
    value: str = Field(default="from-default")
    section: ObservedSection = Field(default_factory=ObservedSection)

    def post_load(self) -> None:
        self.seen_loaded = self.is_loaded
        self.seen_sources = dict(self.field_sources)
        self.seen_set = set(self.fields_set)


class Mode(StrEnum):
    empty = ""
    whitespace = "   "
    active = "active"


class Blanks(DotEnvConfig):
    env_prefix = "BLANK_"
    number: int = Field(default=5)
    flag: bool = Field(default=True)
    text: str = Field(default="fallback")
    optional_number: int | None = Field(default=5)
    items: list[int] = Field(default_factory=lambda: [1])
    choice: Literal["", "   ", "set"] = Field(default="set")
    mode: Mode = Field(default=Mode.active)


class EnvBlank(DotEnvConfig):
    env_prefix = "ENV_BLANK_"
    number: int = Field(default=5)


def _write_env_file(directory: Path, content: str) -> None:
    (directory / ".env").write_text(content, encoding="utf-8")


class TestFieldSourceExport:
    def test_field_source_is_public_and_enumerates_every_origin(self) -> None:
        assert dotenvmodel.FieldSource is FieldSource
        assert "FieldSource" in dotenvmodel.__all__
        assert set(get_args(FieldSource)) == {
            "environ",
            "dotenv",
            "dict",
            "override",
            "default",
        }


class TestBareInstanceState:
    def test_bare_instance_reports_unloaded_with_empty_provenance(self) -> None:
        config = Root()

        assert config.is_loaded is False
        assert dict(config.field_sources) == {}
        assert config.fields_set == frozenset()

    @pytest.mark.parametrize("loaded", [False, True], ids=["bare", "loaded"])
    def test_field_sources_mapping_is_read_only(self, loaded: bool) -> None:
        config = Root.load_from_dict({"APP_NAME": "x"}) if loaded else Root()

        # The mapping is dict-like for readers but must reject writes at runtime;
        # its declared `Mapping` type intentionally exposes no `__setitem__`.
        read_only: Any = config.field_sources
        with pytest.raises(TypeError):
            read_only["name"] = "environ"


class TestLoadRecordsSources:
    def test_load_records_environment_source_per_leaf(self, monkeypatch) -> None:
        monkeypatch.setenv("APP_NAME", "from-env")

        config = Root.load(read_dotfiles=False)

        assert config.is_loaded is True
        assert dict(config.field_sources) == {"name": "environ"}
        assert config.fields_set == frozenset({"name"})

    def test_load_records_dotfile_source(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("APP_NAME", "from-env")
        _write_env_file(tmp_path, "APP_NAME=from-file\n")

        config = Root.load(env_dir=tmp_path, read_environ=False)

        assert config.name == "from-file"
        assert dict(config.field_sources) == {"name": "dotenv"}

    def test_load_from_dict_records_dict_source(self) -> None:
        config = Root.load_from_dict({"APP_NAME": "x", "APP_SECTION_PORT": "99"})

        # The nested section is its own instance with its own provenance; the
        # container field never appears in the parent's map.
        assert dict(config.field_sources) == {"name": "dict"}
        assert config.fields_set == frozenset({"name"})
        assert dict(config.section.field_sources) == {"port": "dict", "host": "default"}
        assert config.section.fields_set == frozenset({"port"})


class TestPrecedence:
    """The recorded source follows the same layer precedence the value does."""

    @pytest.mark.parametrize(
        ("override", "read_environ", "read_dotfiles", "expected_value", "expected_source"),
        [
            pytest.param(False, True, True, "from-env", "environ", id="environ-wins-by-default"),
            pytest.param(True, True, True, "from-file", "dotenv", id="dotfile-wins-with-override"),
            pytest.param(False, False, True, "from-file", "dotenv", id="dotfile-only"),
            pytest.param(
                True, False, True, "from-file", "dotenv", id="override-moot-without-environ"
            ),
            pytest.param(False, True, False, "from-env", "environ", id="dotfiles-disabled"),
            pytest.param(False, False, False, "root", "default", id="no-external-source"),
        ],
    )
    def test_layer_knobs_select_the_value_and_the_recorded_source(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        override: bool,
        read_environ: bool,
        read_dotfiles: bool,
        expected_value: str,
        expected_source: FieldSource,
    ) -> None:
        monkeypatch.setenv("APP_NAME", "from-env")
        _write_env_file(tmp_path, "APP_NAME=from-file\n")

        config = Root.load(
            override=override,
            read_dotfiles=read_dotfiles,
            read_environ=read_environ,
            env_dir=tmp_path,
        )

        assert config.name == expected_value
        assert dict(config.field_sources) == {"name": expected_source}

    def test_blank_value_that_falls_back_to_default_is_not_fields_set(self, monkeypatch) -> None:
        monkeypatch.setenv("ENV_BLANK_NUMBER", "")

        config = EnvBlank.load(read_dotfiles=False)

        assert config.number == 5
        assert dict(config.field_sources) == {"number": "default"}
        assert config.fields_set == frozenset()


class TestBlankValueProvenance:
    @pytest.mark.parametrize(
        (
            "env_var",
            "raw_value",
            "field_name",
            "expected_value",
            "expected_source",
            "expected_fields_set",
        ),
        [
            pytest.param("BLANK_NUMBER", "", "number", 5, "default", frozenset(), id="int-blank"),
            pytest.param(
                "BLANK_NUMBER", "   ", "number", 5, "default", frozenset(), id="int-whitespace"
            ),
            pytest.param("BLANK_FLAG", "", "flag", True, "default", frozenset(), id="bool-blank"),
            pytest.param("BLANK_TEXT", "", "text", "", "dict", frozenset({"text"}), id="str-blank"),
            pytest.param(
                "BLANK_OPTIONAL_NUMBER",
                "",
                "optional_number",
                None,
                "dict",
                frozenset({"optional_number"}),
                id="optional-blank-is-none",
            ),
            pytest.param(
                "BLANK_ITEMS",
                "",
                "items",
                [],
                "dict",
                frozenset({"items"}),
                id="collection-blank",
            ),
            pytest.param(
                "BLANK_CHOICE",
                "",
                "choice",
                "",
                "dict",
                frozenset({"choice"}),
                id="literal-blank-member",
            ),
            pytest.param(
                "BLANK_MODE",
                "",
                "mode",
                Mode.empty,
                "dict",
                frozenset({"mode"}),
                id="enum-blank-member",
            ),
            pytest.param(
                "BLANK_CHOICE",
                "   ",
                "choice",
                "   ",
                "dict",
                frozenset({"choice"}),
                id="literal-whitespace-member",
            ),
            pytest.param(
                "BLANK_MODE",
                "   ",
                "mode",
                Mode.whitespace,
                "dict",
                frozenset({"mode"}),
                id="enum-whitespace-member",
            ),
        ],
    )
    def test_blank_values_record_default_fallback_or_the_winning_external_layer(
        self,
        env_var: str,
        raw_value: str,
        field_name: str,
        expected_value: object,
        expected_source: FieldSource,
        expected_fields_set: frozenset[str],
    ) -> None:
        config = Blanks.load_from_dict({env_var: raw_value})

        assert getattr(config, field_name) == expected_value
        assert config.field_sources[field_name] == expected_source
        assert config.fields_set == expected_fields_set

    def test_unset_field_records_the_default_source(self) -> None:
        config = Blanks.load_from_dict({})

        assert dict(config.field_sources) == {
            "number": "default",
            "flag": "default",
            "text": "default",
            "optional_number": "default",
            "items": "default",
            "choice": "default",
            "mode": "default",
        }
        assert config.fields_set == frozenset()

    def test_blank_dotfile_scalar_falls_back_to_its_default(self, tmp_path: Path) -> None:
        _write_env_file(tmp_path, "ENV_BLANK_NUMBER=\n")

        config = EnvBlank.load(env_dir=tmp_path, read_environ=False)

        assert config.number == 5
        assert dict(config.field_sources) == {"number": "default"}
        assert config.fields_set == frozenset()


class TestPostLoadVisibility:
    def test_post_load_sees_the_current_load_state(self) -> None:
        config = ObservedRoot.load_from_dict({"OBS_VALUE": "x", "OBS_SECTION_PORT": "2"})

        assert config.seen_loaded is True
        assert config.seen_sources == {"value": "dict"}
        assert config.seen_set == {"value"}
        # The nested section's post_load ran too, and saw all of its own state.
        assert config.section.seen_loaded is True
        assert config.section.seen_sources == {"port": "dict"}
        assert config.section.seen_set == frozenset({"port"})


class TestPickleCompatibility:
    def test_bare_instance_round_trips_as_unloaded(self) -> None:
        restored = pickle.loads(pickle.dumps(Root()))

        assert restored.is_loaded is False
        assert dict(restored.field_sources) == {}
        assert restored.fields_set == frozenset()

    def test_loaded_instance_round_trips_with_provenance(self, monkeypatch) -> None:
        monkeypatch.setenv("APP_NAME", "from-env")

        config = Root.load(read_dotfiles=False)
        restored = pickle.loads(pickle.dumps(config))

        assert restored.is_loaded is True
        assert dict(restored.field_sources) == dict(config.field_sources)
        assert restored.fields_set == config.fields_set
        assert restored.name == "from-env"
        assert restored.section.is_loaded is True
        assert dict(restored.section.field_sources) == dict(config.section.field_sources)


class MetricsSection(DotEnvConfig):
    env_prefix = "SVC_METRICS_"
    endpoint: str = Field(default="otel.internal:4317")
    interval: int = Field(default=30, ge=1)


class SvcStackRoot(DotEnvConfig):
    """Assembled schema: selector-chosen cascade, inherited strip policy, sections."""

    env_prefix = "SVC_"
    env_selector_var = "SVC_ENV"
    strip_strings = True
    name: str = Field(default="svc")
    retries: int = Field(default=3, ge=0)
    workers: int = Field(default=2, ge=1)
    metrics: MetricsSection = Field(default_factory=MetricsSection)


def _write_svc_cascade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Layer the cascade so each leaf wins from a different place."""
    (tmp_path / ".env").write_text("SVC_METRICS_ENDPOINT=  otel.base  \n")
    (tmp_path / ".env.prod").write_text("SVC_METRICS_INTERVAL=60\n")
    (tmp_path / ".env.prod.local").write_text("SVC_NAME=local-svc\n")
    monkeypatch.setenv("SVC_ENV", "prod")
    monkeypatch.setenv("SVC_RETRIES", "5")
    monkeypatch.setenv("SVC_WORKERS", "4")


class TestAssembledCascadeProvenance:
    """Provenance stays coherent across sections and across the override slices."""

    def test_full_cascade_records_leaf_local_sources_across_sections(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_svc_cascade(tmp_path, monkeypatch)

        config = SvcStackRoot.load(env_dir=tmp_path)

        # Each leaf reports the layer that actually supplied it: the process
        # environment beats the dotfiles, the selector-chosen `.env.prod`
        # beats the base `.env`, and `.env.prod.local` beats both. The root
        # strips the padded metrics endpoint through the inherited policy.
        assert config.name == "local-svc"
        assert config.retries == 5
        assert config.workers == 4
        assert config.metrics.endpoint == "otel.base"
        assert config.metrics.interval == 60

        assert dict(config.field_sources) == {
            "name": "dotenv",
            "retries": "environ",
            "workers": "environ",
        }
        assert config.fields_set == frozenset({"name", "retries", "workers"})
        # The section container appears on neither map: provenance is
        # leaf-local, and the loaded section publishes its own view.
        assert dict(config.metrics.field_sources) == {"endpoint": "dotenv", "interval": "dotenv"}
        assert config.metrics.fields_set == frozenset({"endpoint", "interval"})

    def test_override_copy_and_reload_keep_provenance_coherent_across_sections(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_svc_cascade(tmp_path, monkeypatch)
        config = SvcStackRoot.load(env_dir=tmp_path)
        sources_before = dict(config.field_sources)
        metrics_before = dict(config.metrics.field_sources)

        copy = config.with_overrides({"retries": 9, "metrics": {"interval": 15}})

        # Overridden leaves record `override` leaf-locally; every untouched
        # leaf keeps the source its layer supplied, on both instances.
        assert copy.retries == 9
        assert copy.metrics.interval == 15
        assert dict(copy.field_sources) == {
            "name": "dotenv",
            "retries": "override",
            "workers": "environ",
        }
        assert dict(copy.metrics.field_sources) == {"endpoint": "dotenv", "interval": "override"}
        assert dict(config.field_sources) == sources_before
        assert dict(config.metrics.field_sources) == metrics_before

        # A failed reload (the non-overridden `workers` constraint) leaves all
        # three maps exactly as they were.
        monkeypatch.setenv("SVC_WORKERS", "0")
        with pytest.raises(ConstraintViolationError):
            copy.reload()
        assert dict(copy.field_sources) == {
            "name": "dotenv",
            "retries": "override",
            "workers": "environ",
        }
        assert dict(copy.metrics.field_sources) == {"endpoint": "dotenv", "interval": "override"}

        # A successful bare reload replays the recorded overrides and
        # refreshes the rest from the updated cascade.
        monkeypatch.setenv("SVC_WORKERS", "4")
        (tmp_path / ".env.prod").write_text("SVC_METRICS_INTERVAL=90\n")

        copy.reload()

        assert copy.retries == 9
        assert copy.field_sources["retries"] == "override"
        assert copy.metrics.interval == 15
        assert copy.metrics.field_sources["interval"] == "override"
        assert copy.workers == 4
        assert copy.field_sources["workers"] == "environ"
        assert copy.metrics.endpoint == "otel.base"
        assert copy.metrics.field_sources["endpoint"] == "dotenv"
        # The source instance never moved.
        assert config.retries == 5
        assert config.metrics.interval == 60


class TestMultiAliasAndOptionalSectionProvenance:
    """Provenance stays exact for fallback aliases and optional nested sections."""

    def test_multi_alias_fallback_reports_winning_layer_and_matched_env_var(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        observed: list[str] = []

        def record_ctx(value: str, ctx: ValidatorContext) -> str:
            observed.append(ctx.env_var_name)
            return value

        class AliasApp(DotEnvConfig):
            api_key: str = Field(
                default="default-key",
                alias=["NEW_API_KEY", "OLD_API_KEY"],
                validator=record_ctx,
            )
            workers: int = Field(default=4, alias=["NEW_WORKERS", "OLD_WORKERS"])

        # Fallback alias in os.environ wins over primary alias in .env under override=False.
        monkeypatch.delenv("NEW_API_KEY", raising=False)
        monkeypatch.delenv("NEW_WORKERS", raising=False)
        (tmp_path / ".env").write_text("NEW_API_KEY=from-dotenv\nNEW_WORKERS=8\n")
        monkeypatch.setenv("OLD_API_KEY", "from-environ")
        monkeypatch.setenv("OLD_WORKERS", "")

        cfg = AliasApp.load(env_dir=tmp_path, load_local=False)
        assert cfg.api_key == "from-environ"
        assert cfg.field_sources["api_key"] == "environ"
        assert "api_key" in cfg.fields_set
        assert observed[-1] == "OLD_API_KEY"
        # Blank fallback in higher layer suppresses .env primary and resolves default.
        assert cfg.workers == 4
        assert cfg.field_sources["workers"] == "default"
        assert "workers" not in cfg.fields_set

        # override=True flips layer priority: .env fallback beats os.environ primary.
        monkeypatch.delenv("OLD_API_KEY")
        monkeypatch.setenv("NEW_API_KEY", "from-environ-primary")
        (tmp_path / ".env").write_text("OLD_API_KEY=from-dotenv-fallback\n")

        cfg_override = AliasApp.load(env_dir=tmp_path, override=True, load_local=False)
        assert cfg_override.api_key == "from-dotenv-fallback"
        assert cfg_override.field_sources["api_key"] == "dotenv"
        assert observed[-1] == "OLD_API_KEY"

        # load_from_dict() fallback alias records "dict" and reports matched alias.
        cfg_dict = AliasApp.load_from_dict({"OLD_API_KEY": "from-dict"})
        assert cfg_dict.api_key == "from-dict"
        assert cfg_dict.field_sources["api_key"] == "dict"
        assert observed[-1] == "OLD_API_KEY"

        # Explicit override records "override" and reports primary alias.
        cfg_layered = AliasApp.load(
            env_dir=tmp_path, load_local=False, overrides={"api_key": "from-override"}
        )
        assert cfg_layered.api_key == "from-override"
        assert cfg_layered.field_sources["api_key"] == "override"
        assert observed[-1] == "NEW_API_KEY"

    def test_optional_nested_section_provenance_is_leaf_local_and_never_phantoms_parent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class OptCache(DotEnvConfig):
            env_prefix = "PROV_CACHE_"
            host: str = Field(default="localhost")
            port: int = Field(default=6379)

        class OptRoot(DotEnvConfig):
            env_prefix = "PROV_ROOT_"
            name: str = Field(default="svc")
            cache: OptCache | None = Field(default=None)
            defaulted_cache: OptCache | None = Field(default_factory=OptCache)

        # Inactive None leaves no phantom entry; default_factory hydrates as loaded defaults.
        inactive = OptRoot.load(read_dotfiles=False)
        assert inactive.cache is None
        assert dict(inactive.field_sources) == {"name": "default"}
        assert inactive.fields_set == frozenset()
        assert inactive.defaulted_cache is not None
        assert inactive.defaulted_cache.is_loaded is True
        assert dict(inactive.defaulted_cache.field_sources) == {
            "host": "default",
            "port": "default",
        }
        assert inactive.defaulted_cache.fields_set == frozenset()

        # Active optional section publishes its own leaf-local provenance; parent omits it.
        (tmp_path / ".env").write_text("PROV_CACHE_PORT=6380\n")
        monkeypatch.setenv("PROV_CACHE_HOST", "redis.internal")

        active = OptRoot.load(env_dir=tmp_path, load_local=False)
        assert active.cache is not None
        assert active.cache.is_loaded is True
        assert dict(active.cache.field_sources) == {"host": "environ", "port": "dotenv"}
        assert active.cache.fields_set == frozenset({"host", "port"})
        assert "cache" not in active.field_sources
        assert "cache" not in active.fields_set


class TestSingleFieldSourceMatchesTheLoadMap:
    """`load_field_with_source()` reports what `load()` records in `field_sources`."""

    @pytest.mark.parametrize(
        ("env_var", "raw_value"),
        [
            pytest.param("BLANK_NUMBER", "", id="int-blank"),
            pytest.param("BLANK_NUMBER", "   ", id="int-whitespace"),
            pytest.param("BLANK_FLAG", "", id="bool-blank"),
            pytest.param("BLANK_TEXT", "", id="str-blank"),
            pytest.param("BLANK_OPTIONAL_NUMBER", "", id="optional-blank"),
            pytest.param("BLANK_ITEMS", "", id="collection-blank"),
            pytest.param("BLANK_CHOICE", "", id="literal-blank-member"),
            pytest.param("BLANK_MODE", "", id="enum-blank-member"),
            pytest.param("BLANK_CHOICE", "   ", id="literal-whitespace-member"),
            pytest.param("BLANK_MODE", "   ", id="enum-whitespace-member"),
        ],
    )
    def test_blank_value_sources_match_the_full_load_across_field_kinds(
        self, monkeypatch: pytest.MonkeyPatch, env_var: str, raw_value: str
    ) -> None:
        monkeypatch.setenv(env_var, raw_value)
        loaded = Blanks.load(read_dotfiles=False)

        for spec in Blanks.iter_fields():
            value, source = Blanks.load_field_with_source(spec.field_name, read_dotfiles=False)

            assert value == getattr(loaded, spec.field_name)
            assert source == loaded.field_sources[spec.field_name]
            # The Golden Provenance Invariant: a single-field lookup reports
            # `"default"` exactly when a full load leaves the field out of
            # `fields_set`, and require_explicit enforces that same boundary.
            assert (source != "default") is (spec.field_name in loaded.fields_set)
            if source == "default":
                with pytest.raises(MissingFieldError):
                    Blanks.load_field_with_source(
                        spec.field_name, read_dotfiles=False, require_explicit=True
                    )
            else:
                assert Blanks.load_field_with_source(
                    spec.field_name, read_dotfiles=False, require_explicit=True
                ) == (value, source)

    def test_external_sources_match_the_load_map_across_sections(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_svc_cascade(tmp_path, monkeypatch)
        loaded = SvcStackRoot.load(env_dir=tmp_path)

        for spec in SvcStackRoot.iter_fields(recursive=True):
            owner = reduce(getattr, spec.field_path[:-1], loaded)
            value, source = SvcStackRoot.load_field_with_source(spec.dotted_name, env_dir=tmp_path)

            assert value == reduce(getattr, spec.field_path, loaded), spec.dotted_name
            assert source == owner.field_sources[spec.field_name], spec.dotted_name
            assert (source != "default") is (spec.field_name in owner.fields_set)
