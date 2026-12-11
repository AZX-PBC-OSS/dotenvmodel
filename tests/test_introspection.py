"""Behavioural tests for the public schema introspection surface.

`FieldSpec` and the `iter_fields()` / `env_var_names()` / `env_prefixes()`
classmethods expose the exact leaves `load()` reads without reaching into
private schema internals.
"""

from collections.abc import Callable
from dataclasses import FrozenInstanceError
from typing import Literal

import pytest

from dotenvmodel import DotEnvConfig, Field, FieldSpec, SecretStr
from dotenvmodel.fields import FieldInfo


class _Section(DotEnvConfig):
    env_prefix = "APP_SECTION_"
    port: int = Field(default=10)
    label: str = Field(default="section-label", alias="SECTION_LABEL")


type _SectionAlias = _Section


class _Outer(DotEnvConfig):
    env_prefix = "APP_"
    name: str = Field(default="outer")
    section: _Section = Field(default_factory=_Section)


class TestFieldSpecProperties:
    """A spec describes one leaf: its names, type, ownership, and flags."""

    def test_flat_leaf_exposes_its_full_contract(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            host: str = Field(default="localhost", metadata={"owner": "platform"})

        (spec,) = Config.iter_fields()

        assert isinstance(spec, FieldSpec)
        assert spec.field_path == ("host",)
        assert spec.field_name == "host"
        assert spec.dotted_name == "host"
        assert spec.env_var == "APP_HOST"
        assert spec.section_cls is Config
        assert spec.field_type is str
        assert spec.required is False
        assert spec.has_default is True
        assert spec.sensitive is False
        assert spec.metadata == {"owner": "platform"}

    def test_required_field_reports_no_default(self) -> None:
        class Config(DotEnvConfig):
            api_key: str = Field()

        (spec,) = Config.iter_fields()

        assert spec.required is True
        assert spec.has_default is False

    def test_declared_sensitive_flag_marks_a_plain_field(self) -> None:
        class Config(DotEnvConfig):
            plain_key: str = Field(default="", sensitive=True)

        (spec,) = Config.iter_fields()

        assert spec.sensitive is True

    def test_types_holding_secrets_are_sensitive_without_the_flag(self) -> None:
        class Config(DotEnvConfig):
            token: SecretStr = Field(default=SecretStr("x"))
            keys: list[SecretStr] = Field(default_factory=list)
            hosts: list[str] = Field(default_factory=list)

        sensitive = {spec.dotted_name: spec.sensitive for spec in Config.iter_fields()}

        assert sensitive == {"token": True, "keys": True, "hosts": False}

    def test_spec_is_immutable(self) -> None:
        class Config(DotEnvConfig):
            value: str = Field(default="x")

        (spec,) = Config.iter_fields()

        assert not hasattr(spec, "__dict__")
        with pytest.raises(FrozenInstanceError):
            spec.env_var = "OTHER"  # type: ignore[misc]  # ty: ignore[invalid-assignment]


class TestFieldSpecRepr:
    """`repr(spec)` is safe for logs: no defaults, types, or metadata."""

    def test_repr_omits_secret_material_metadata_and_types(self) -> None:
        class Config(DotEnvConfig):
            token: SecretStr = Field(
                default=SecretStr("hunter2-plaintext"),
                metadata={"owner": "platform-team"},
            )
            mode: Literal["prod-credential-literal"] = Field(default="prod-credential-literal")

        by_name = {spec.dotted_name: spec for spec in Config.iter_fields()}

        token_repr = repr(by_name["token"])
        for leaked in (
            "hunter2-plaintext",
            "platform-team",
            "SecretStr",
            "FieldInfo",
            "default",
        ):
            assert leaked not in token_repr
        assert "token" in token_repr
        assert "TOKEN" in token_repr

        assert "prod-credential-literal" not in repr(by_name["mode"])


class TestIterFields:
    """`iter_fields()` walks the real loadable leaves of the config tree."""

    def test_nested_leaves_are_flattened_with_their_owning_section(self) -> None:
        specs = list(_Outer.iter_fields())

        assert [spec.dotted_name for spec in specs] == ["name", "section.port", "section.label"]
        assert [spec.field_name for spec in specs] == ["name", "port", "label"]
        assert [spec.env_var for spec in specs] == [
            "APP_NAME",
            "APP_SECTION_PORT",
            "SECTION_LABEL",
        ]
        assert specs[0].section_cls is _Outer
        assert specs[1].section_cls is _Section

    def test_non_recursive_omits_nested_sections_instead_of_inventing_env_vars(self) -> None:
        specs = list(_Outer.iter_fields(recursive=False))

        assert [spec.dotted_name for spec in specs] == ["name"]
        assert [spec.env_var for spec in specs] == ["APP_NAME"]

    def test_inherited_and_type_aliased_fields_are_reported(self) -> None:
        class Base(DotEnvConfig):
            env_prefix = "BASE_"
            base_value: str = Field(default="b")

        class Derived(Base):
            env_prefix = "DERIVED_"
            section: _SectionAlias = Field(default_factory=_Section)

        specs = list(Derived.iter_fields())

        assert [spec.dotted_name for spec in specs] == [
            "base_value",
            "section.port",
            "section.label",
        ]
        assert specs[0].env_var == "DERIVED_BASE_VALUE"
        assert specs[1].env_var == "APP_SECTION_PORT"

    def test_field_info_carries_the_owning_sections_resolved_policies(self) -> None:
        class Section(DotEnvConfig):
            env_prefix = "SECTION_"
            token: SecretStr = Field(default=SecretStr("x"))

        class Root(DotEnvConfig):
            strip_strings = True
            url_unquote_secrets = False
            interpolate_values = False
            section: Section = Field(default_factory=Section)

        (spec,) = Root.iter_fields()

        assert spec.strip_strings is True
        assert spec.field_info.url_unquote is False
        assert spec.field_info.interpolate is False
        assert spec.section_cls is Section

    def test_shared_section_resolution_is_isolated_between_parent_policies(self) -> None:
        class Section(DotEnvConfig):
            token: SecretStr = Field(default=SecretStr("x"))

        class DefaultRoot(DotEnvConfig):
            section: Section = Field(default_factory=Section)

        class OptOutRoot(DotEnvConfig):
            strip_strings = True
            url_unquote_secrets = False
            interpolate_values = False
            section: Section = Field(default_factory=Section)

        (default_spec,) = DefaultRoot.iter_fields()
        (opt_out_spec,) = OptOutRoot.iter_fields()
        (standalone_spec,) = Section.iter_fields()

        assert default_spec.strip_strings is False
        assert default_spec.field_info.url_unquote is True
        assert default_spec.field_info.interpolate is True
        assert opt_out_spec.strip_strings is True
        assert opt_out_spec.field_info.url_unquote is False
        assert opt_out_spec.field_info.interpolate is False
        assert standalone_spec.field_info.url_unquote is True
        assert standalone_spec.field_info.interpolate is True

    @pytest.mark.parametrize(
        "introspect",
        [
            pytest.param(lambda config_cls: list(config_cls.iter_fields()), id="iter-fields"),
            pytest.param(lambda config_cls: config_cls.env_var_names(), id="env-var-names"),
            pytest.param(lambda config_cls: config_cls.env_prefixes(), id="env-prefixes"),
        ],
    )
    def test_cyclic_config_raises_instead_of_recursing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        introspect: Callable[[type[DotEnvConfig]], object],
    ) -> None:
        class NodeA(DotEnvConfig):
            pass

        class NodeB(DotEnvConfig):
            pass

        monkeypatch.setattr(NodeA, "_fields", {"child": (NodeB, FieldInfo())})
        monkeypatch.setattr(NodeB, "_fields", {"parent": (NodeA, FieldInfo())})

        with pytest.raises(
            ValueError, match=r"cyclic nested configuration: NodeA -> NodeB -> NodeA"
        ):
            introspect(NodeA)


class TestEnvVarNames:
    """`env_var_names()` names exactly the leaves `iter_fields()` reports."""

    def test_names_match_iter_fields_one_to_one(self) -> None:
        assert _Outer.env_var_names() == frozenset(spec.env_var for spec in _Outer.iter_fields())
        assert _Outer.env_var_names(recursive=False) == frozenset(
            spec.env_var for spec in _Outer.iter_fields(recursive=False)
        )

    def test_non_recursive_omits_nested_section_names(self) -> None:
        assert _Outer.env_var_names(recursive=False) == frozenset({"APP_NAME"})

    def test_selector_variable_is_not_a_value_name(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENV"
            mode: str = Field(default="dev")

        assert Config.env_var_names() == frozenset({"APP_MODE"})

    def test_reported_names_load_back_to_their_reported_paths(self) -> None:
        values = {
            "APP_NAME": "loaded-name",
            "APP_SECTION_PORT": "42",
            "SECTION_LABEL": "loaded-label",
        }
        assert set(values) == _Outer.env_var_names()

        loaded = _Outer.load_from_dict(values)

        assert loaded.name == "loaded-name"
        assert loaded.section.port == 42
        assert loaded.section.label == "loaded-label"


class TestEnvPrefixes:
    """`env_prefixes()` reports the distinct non-empty prefixes in the tree."""

    def test_recursive_includes_prefixed_nested_and_fieldless_sections(self) -> None:
        class FieldlessSection(DotEnvConfig):
            env_prefix = "APP_EMPTY_"

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            section: _Section = Field(default_factory=_Section)
            fieldless: FieldlessSection = Field(default_factory=FieldlessSection)

        assert Root.env_prefixes() == frozenset({"APP_", "APP_SECTION_", "APP_EMPTY_"})

    def test_empty_prefix_root_reports_only_nested_prefixes(self) -> None:
        class Root(DotEnvConfig):
            section: _Section = Field(default_factory=_Section)

        assert Root.env_prefixes() == frozenset({"APP_SECTION_"})
        assert Root.env_prefixes(recursive=False) == frozenset()

    def test_non_recursive_reports_only_the_class_own_prefix(self) -> None:
        assert _Outer.env_prefixes(recursive=False) == frozenset({"APP_"})
        assert _Outer.env_prefixes() == frozenset({"APP_", "APP_SECTION_"})
