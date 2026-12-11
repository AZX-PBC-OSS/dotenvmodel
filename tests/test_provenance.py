"""Behavioural tests for load state and leaf-local value provenance.

Covers the public `is_loaded`, `field_sources`, and `fields_set` properties and
the `FieldSource` export: which layer supplied each leaf value, that the map is
leaf-local and read-only, and that it survives a pickle round trip. Reload
atomicity lives in `test_reload.py` and nested-section load state in
`test_nested_config.py`, next to the behaviour they exercise.
"""

import pickle
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, get_args

import pytest

import dotenvmodel
from dotenvmodel import DotEnvConfig, Field, FieldSource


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
