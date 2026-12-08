"""Tests for recursive describe output and the public truncate controls.

A nested `DotEnvConfig` field is flattened into its leaves: one row per real
env var, with the nested class's own `env_prefix` and a dotted `field_name`
path. `truncate` controls value-level truncation on every public entry point.
"""

import json

import pytest

from dotenvmodel import DotEnvConfig, Field, SecretStr, describe_configs
from dotenvmodel.describe import describe_single
from dotenvmodel.describe.formatters import describe_class
from dotenvmodel.fields import FieldInfo


class Section(DotEnvConfig):
    env_prefix = "APP_SECTION_"
    port: int = Field(default=10, ge=1, le=100, description="Listening port")
    label: str = Field(default="section-label", description="Section label")


class Outer(DotEnvConfig):
    env_prefix = "APP_"
    name: str = Field(default="outer")
    section: Section = Field(default_factory=Section)


class TestRecursiveDescribe:
    """Nested config sections render as their real, settable env vars."""

    def test_nested_leaves_replace_the_section_row(self) -> None:
        _, _, fields = describe_class(Outer)

        assert [f.env_var for f in fields] == [
            "APP_NAME",
            "APP_SECTION_PORT",
            "APP_SECTION_LABEL",
        ]
        assert [f.field_name for f in fields] == ["name", "section.port", "section.label"]
        assert [f.type_name for f in fields] == ["str", "int", "str"]

    def test_nested_prefix_is_the_sections_own_not_composed_with_the_parent(self) -> None:
        _, _, fields = describe_class(Outer)

        port = next(f for f in fields if f.field_name == "section.port")
        assert port.env_var == "APP_SECTION_PORT"
        assert "APP_APP_SECTION_PORT" not in {f.env_var for f in fields}

    def test_nested_alias_ignores_the_nested_prefix(self) -> None:
        class Aliased(DotEnvConfig):
            env_prefix = "APP_SECTION_"
            token: str = Field(default="x", alias="SECTION_TOKEN")

        class WithAlias(DotEnvConfig):
            section: Aliased = Field(default_factory=Aliased)

        _, _, fields = describe_class(WithAlias)

        assert [f.env_var for f in fields] == ["SECTION_TOKEN"]
        assert [f.field_name for f in fields] == ["section.token"]

    def test_deeply_nested_leaves_carry_their_full_path(self) -> None:
        class Middle(DotEnvConfig):
            inner: Section = Field(default_factory=Section)

        class Top(DotEnvConfig):
            middle: Middle = Field(default_factory=Middle)

        _, _, fields = describe_class(Top)

        assert [f.field_name for f in fields] == ["middle.inner.port", "middle.inner.label"]
        assert [f.env_var for f in fields] == ["APP_SECTION_PORT", "APP_SECTION_LABEL"]

    def test_sibling_reuse_of_the_same_section_class_is_allowed(self) -> None:
        class Siblings(DotEnvConfig):
            left: Section = Field(default_factory=Section)
            right: Section = Field(default_factory=Section)

        _, _, fields = describe_class(Siblings)

        assert [f.field_name for f in fields] == [
            "left.port",
            "left.label",
            "right.port",
            "right.label",
        ]

    def test_recursive_false_preserves_the_shallow_section_row(self) -> None:
        _, _, fields = describe_class(Outer, recursive=False)

        assert [f.env_var for f in fields] == ["APP_NAME", "APP_SECTION"]
        assert [f.field_name for f in fields] == ["name", "section"]
        assert fields[1].type_name == "Section"

    def test_generate_env_example_emits_the_nested_env_vars(self) -> None:
        example = Outer.generate_env_example()

        assert "# APP_SECTION_PORT=10" in example
        assert '# APP_SECTION_LABEL="section-label"' in example
        assert "# APP_SECTION=" not in example

    def test_dotenv_header_does_not_claim_nested_leaves_share_the_parent_prefix(self) -> None:
        class IndependentSection(DotEnvConfig):
            env_prefix = "INDEPENDENT_"
            value: str = Field(default="x")

        class Root(DotEnvConfig):
            env_prefix = "ROOT_"
            section: IndependentSection = Field(default_factory=IndependentSection)

        example = Root.generate_env_example()

        assert "# Top-level env_prefix: ROOT_" in example
        assert "# All variables prefixed with:" not in example
        assert '# INDEPENDENT_VALUE="x"' in example

    def test_nested_secret_defaults_stay_masked_in_env_examples(self) -> None:
        class SecretSection(DotEnvConfig):
            env_prefix = "APP_SECRET_"
            token: SecretStr = Field(default=SecretStr("nested-plaintext"))

        class WithSecret(DotEnvConfig):
            section: SecretSection = Field(default_factory=SecretSection)

        example = WithSecret.generate_env_example()

        assert "nested-plaintext" not in example
        assert "# APP_SECRET_TOKEN=your_secret_here" in example

    def test_generate_env_example_recursive_false_emits_the_opaque_section(self) -> None:
        example = Outer.generate_env_example(recursive=False)

        assert "# APP_SECTION=" in example
        assert "APP_SECTION_PORT" not in example

    def test_optional_nested_section_stays_a_scalar_leaf(self) -> None:
        """`Optional[Nested]` is a Union, so it is not a section at runtime either."""

        class MaybeOuter(DotEnvConfig):
            env_prefix = "APP_"
            section: Section | None = Field(default=None)

        _, _, fields = describe_class(MaybeOuter)

        assert [f.env_var for f in fields] == ["APP_SECTION"]
        assert fields[0].type_name == "Section | None"

    def test_nested_leaf_uses_the_owning_classes_strip_default(self) -> None:
        class StrippingSection(DotEnvConfig):
            env_prefix = "APP_STRIP_"
            strip_strings = True
            value: str = Field(default="x")

        class PlainOuter(DotEnvConfig):
            section: StrippingSection = Field(default_factory=StrippingSection)

        _, _, fields = describe_class(PlainOuter)

        assert "strip" in fields[0].constraints

    def test_parent_strip_default_does_not_leak_into_a_nested_section(self) -> None:
        class PlainSection(DotEnvConfig):
            env_prefix = "APP_PLAIN_"
            value: str = Field(default="x")

        class StrippingOuter(DotEnvConfig):
            strip_strings = True
            section: PlainSection = Field(default_factory=PlainSection)

        _, _, fields = describe_class(StrippingOuter)

        assert "strip" not in fields[0].constraints

    def test_json_output_flattens_nested_fields_with_the_existing_schema(self) -> None:
        data = json.loads(Outer.describe(output_format="json"))

        assert [f["field_name"] for f in data["fields"]] == [
            "name",
            "section.port",
            "section.label",
        ]
        assert set(data["fields"][0]) == {
            "env_var",
            "field_name",
            "type_name",
            "required",
            "default",
            "description",
            "constraints",
            "separator",
        }

    def test_describe_classmethod_forwards_recursive(self) -> None:
        output = Outer.describe(output_format="json", recursive=False)

        assert [f["field_name"] for f in json.loads(output)["fields"]] == ["name", "section"]

    def test_describe_single_forwards_recursive(self) -> None:
        output = describe_single(Outer, output_format="json", recursive=False)

        assert [f["field_name"] for f in json.loads(output)["fields"]] == ["name", "section"]

    def test_describe_configs_json_forwards_recursive(self) -> None:
        data = json.loads(describe_configs([Outer], output_format="json"))
        shallow = json.loads(describe_configs([Outer], output_format="json", recursive=False))

        assert "section.port" in {f["field_name"] for f in data[0]["fields"]}
        assert [f["field_name"] for f in shallow[0]["fields"]] == ["name", "section"]

    def test_true_cycle_raises_instead_of_recursing(self) -> None:
        """A cycle is unreachable through class definitions, so the schema is supplied directly.

        A forward reference stays a string annotation, so no pair of classes can
        express `A -> B -> A` through `_fields`. The guard exists for
        defensive safety; this pins that it fails loudly rather than recursing.
        """

        class NodeA(DotEnvConfig):
            @classmethod
            def get_fields(cls) -> dict[str, tuple[type, FieldInfo]]:
                return {"child": (NodeB, FieldInfo())}

        class NodeB(DotEnvConfig):
            @classmethod
            def get_fields(cls) -> dict[str, tuple[type, FieldInfo]]:
                return {"parent": (NodeA, FieldInfo())}

        with pytest.raises(
            ValueError, match=r"cyclic nested configuration: NodeA -> NodeB -> NodeA"
        ):
            describe_class(NodeA)


class TestTruncate:
    """`truncate` defaults per format and overrides it on every entry point."""

    @staticmethod
    def _config() -> type[DotEnvConfig]:
        class Config(DotEnvConfig):
            value: str = Field(
                default="x" * 40,
                description="y" * 60,
            )

        return Config

    def test_none_keeps_the_per_format_default(self) -> None:
        config = self._config()

        assert "x" * 40 not in config.describe(output_format="table")
        assert "x" * 40 not in config.describe(output_format="markdown")
        # Full-value formats do not truncate unless asked.
        for output_format in ("json", "dotenv", "html"):
            output = config.describe(output_format=output_format)
            assert "x" * 40 in output
            assert "y" * 60 in output

    def test_false_renders_full_values_in_every_format(self) -> None:
        config = self._config()

        for output_format in ("table", "markdown", "json", "dotenv", "html"):
            output = config.describe(output_format=output_format, truncate=False)
            assert "x" * 40 in output, output_format
            assert "y" * 60 in output, output_format

    def test_true_forces_truncation_in_full_value_formats(self) -> None:
        config = self._config()

        for output_format in ("json", "dotenv", "html"):
            output = config.describe(output_format=output_format, truncate=True)
            assert "x" * 40 not in output, output_format
            assert "y" * 60 not in output, output_format
            assert "..." in output, output_format

    def test_explicit_flag_controls_constraints_in_every_format(self) -> None:
        pattern = "a" * 40

        class Config(DotEnvConfig):
            value: str = Field(default="x", regex=pattern)

        for output_format in ("table", "markdown", "json", "dotenv", "html"):
            assert pattern in Config.describe(output_format=output_format, truncate=False)
            assert pattern not in Config.describe(output_format=output_format, truncate=True)

    def test_describe_configs_forwards_truncate_to_json(self) -> None:
        config = self._config()

        untruncated = json.loads(describe_configs([config], output_format="json"))
        truncated = json.loads(describe_configs([config], output_format="json", truncate=True))

        assert untruncated[0]["fields"][0]["description"] == "y" * 60
        assert truncated[0]["fields"][0]["description"].endswith("...")

    def test_describe_configs_forwards_false_to_the_table_renderer(self) -> None:
        config = self._config()

        output = describe_configs([config], truncate=False)

        assert "x" * 40 in output
        assert "y" * 60 in output
