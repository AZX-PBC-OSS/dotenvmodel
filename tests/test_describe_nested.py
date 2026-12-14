"""Tests for recursive describe output and the public truncate controls.

A nested `DotEnvConfig` field is flattened into its leaves: one row per real
env var, with the nested class's own `env_prefix` and a dotted `field_name`
path. `truncate` controls value-level truncation on every public entry point.
"""

import json
from datetime import date
from enum import Enum
from pathlib import Path
from typing import Literal

import pytest

from dotenvmodel import (
    DotEnvConfig,
    Field,
    PostgresDsn,
    SecretStr,
    describe_configs,
    read_env_files,
)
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


# PEP 695 aliases keep these cross-references lazy, so the cycle is declared
# the way a user would declare it.
type _CyclicChild = _CyclicSection | None
type _CyclicParent = _CyclicRoot | None


class _CyclicRoot(DotEnvConfig):
    """Root of a schema whose section points back at it."""

    env_prefix = "CYCLIC_ROOT_"
    child: _CyclicChild = Field(default=None)


class _CyclicSection(DotEnvConfig):
    """Section closing the cycle by pointing back at the root."""

    env_prefix = "CYCLIC_SECTION_"
    parent: _CyclicParent = Field(default=None)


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

    def test_sibling_reuse_preserves_independent_factory_evaluation(self) -> None:
        calls: list[int] = []

        def next_value() -> str:
            calls.append(len(calls) + 1)
            return f"value-{len(calls)}"

        class Shared(DotEnvConfig):
            value: str = Field(default_factory=next_value)

        class Siblings(DotEnvConfig):
            left: Shared = Field(default_factory=Shared)
            right: Shared = Field(default_factory=Shared)

        _, _, fields = describe_class(Siblings)

        assert calls == [1, 2]
        assert [field.default for field in fields] == ['"value-1"', '"value-2"']

    def test_recursive_false_preserves_the_shallow_section_row(self) -> None:
        _, _, fields = describe_class(Outer, recursive=False)

        assert [f.env_var for f in fields] == ["APP_NAME", "APP_SECTION"]
        assert [f.field_name for f in fields] == ["name", "section"]
        assert fields[1].type_name == "Section"

    def test_generate_env_example_emits_the_nested_env_vars(self) -> None:
        example = Outer.generate_env_example()

        # Every leaf's env var starts with the parent prefix (the nested
        # prefix extends it), so the header claims the shared prefix.
        assert "# All variables prefixed with: APP_" in example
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

    def test_optional_nested_section_expands_into_its_leaves(self) -> None:
        class MaybeOuter(DotEnvConfig):
            env_prefix = "APP_"
            section: Section | None = Field(default=None)

        _, _, fields = describe_class(MaybeOuter)

        assert [f.env_var for f in fields] == ["APP_SECTION_PORT", "APP_SECTION_LABEL"]
        assert [f.field_name for f in fields] == ["section.port", "section.label"]

    def test_a_leaf_inside_an_optional_section_is_never_mandatory(self) -> None:
        class RequiredLeafSection(DotEnvConfig):
            env_prefix = "APP_REQ_"
            token: str = Field()

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            maybe: RequiredLeafSection | None = Field(default=None)
            always: RequiredLeafSection = Field(default_factory=RequiredLeafSection)

        _, _, fields = describe_class(Root)

        # `maybe.token` may legitimately never resolve: the section is absent.
        # `always.token` is required exactly as the declaration says.
        assert [(f.field_name, f.required) for f in fields] == [
            ("maybe.token", False),
            ("always.token", True),
        ]

    def test_optional_nested_section_is_one_opaque_row_when_shallow(self) -> None:
        class MaybeOuter(DotEnvConfig):
            env_prefix = "APP_"
            section: Section | None = Field(default=None)

        _, _, rows = describe_class(MaybeOuter, recursive=False)

        assert [row.field_name for row in rows] == ["section"]
        assert rows[0].type_name == "Section | None"

    def test_nested_leaf_uses_the_owning_classes_strip_default(self) -> None:
        class StrippingSection(DotEnvConfig):
            env_prefix = "APP_STRIP_"
            strip_strings = True
            value: str = Field(default="x")

        class PlainOuter(DotEnvConfig):
            section: StrippingSection = Field(default_factory=StrippingSection)

        _, _, fields = describe_class(PlainOuter)

        assert "strip" in fields[0].constraints

    def test_parent_strip_default_reaches_a_nested_section(self) -> None:
        """A nested section inherits the parent's strip default unless it declares its own."""

        class InheritingSection(DotEnvConfig):
            env_prefix = "APP_PLAIN_"
            value: str = Field(default="x")

        class OwnSection(DotEnvConfig):
            env_prefix = "APP_OWN_"
            strip_strings = False
            value: str = Field(default="x")

        class StrippingOuter(DotEnvConfig):
            strip_strings = True
            inheriting: InheritingSection = Field(default_factory=InheritingSection)
            own: OwnSection = Field(default_factory=OwnSection)

        _, _, fields = describe_class(StrippingOuter)

        assert [field.field_name for field in fields] == ["inheriting.value", "own.value"]
        assert "strip" in fields[0].constraints
        assert "strip" not in fields[1].constraints

    def test_policies_reach_three_levels_while_shallow_rows_stay_opaque(self) -> None:
        """Recursive rows mirror runtime policies; shallow rows remain section-only."""

        class Leaf(DotEnvConfig):
            env_prefix = "LEAF_"
            name: str = Field(default="x")
            api_key: SecretStr = Field(default=SecretStr("x"))

        class Middle(DotEnvConfig):
            env_prefix = "MID_"
            leaf: Leaf = Field(default_factory=Leaf)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            strip_strings = True
            url_unquote_secrets = False
            middle: Middle = Field(default_factory=Middle)

        _, _, recursive_rows = describe_class(Root)
        constraints = {row.field_name: row.constraints for row in recursive_rows}
        assert "strip" in constraints["middle.leaf.name"]
        assert "url_unquote=False" in constraints["middle.leaf.api_key"]

        _, _, shallow_rows = describe_class(Root, recursive=False)
        assert [row.field_name for row in shallow_rows] == ["middle"]
        assert "strip" not in shallow_rows[0].constraints
        assert "url_unquote" not in shallow_rows[0].constraints

    def test_one_nested_override_leaves_the_other_policies_inherited(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each setting resolves independently across runtime loading and describe."""

        class Leaf(DotEnvConfig):
            env_prefix = "LEAF_"
            strip_strings = False
            name: str = Field()
            api_key: SecretStr = Field()
            from_default: str = Field(default="${BASE}/v1")

        class Root(DotEnvConfig):
            strip_strings = True
            url_unquote_secrets = False
            interpolate_values = False
            leaf: Leaf = Field(default_factory=Leaf)

        monkeypatch.setenv("BASE", "resolved")
        config = Root.load_from_dict({"LEAF_NAME": "  x  ", "LEAF_API_KEY": "a%2Fb"})

        assert config.leaf.name == "  x  "
        assert config.leaf.api_key.get_secret_value() == "a%2Fb"
        assert config.leaf.from_default == "${BASE}/v1"

        constraints = {row.field_name: row.constraints for row in describe_class(Root)[2]}
        assert "strip" not in constraints["leaf.name"]
        assert "url_unquote=False" in constraints["leaf.api_key"]
        assert "interpolate=False" in constraints["leaf.from_default"]

    def test_parent_finiteness_policy_reaches_a_nested_section(self) -> None:
        class Leaf(DotEnvConfig):
            env_prefix = "LEAF_"
            ratio: float = Field(default=1.0)

        class Root(DotEnvConfig):
            allow_non_finite = False
            leaf: Leaf = Field(default_factory=Leaf)

        _, _, fields = describe_class(Root)

        assert [field.field_name for field in fields] == ["leaf.ratio"]
        assert "finite" in fields[0].constraints

    def test_nested_section_override_leaves_the_parent_finiteness_policy(self) -> None:
        class InheritingSection(DotEnvConfig):
            env_prefix = "LEAF_"
            ratio: float = Field(default=1.0)

        class PermissiveSection(DotEnvConfig):
            env_prefix = "OWN_"
            allow_non_finite = True
            ratio: float = Field(default=1.0)

        class Root(DotEnvConfig):
            allow_non_finite = False
            inheriting: InheritingSection = Field(default_factory=InheritingSection)
            own: PermissiveSection = Field(default_factory=PermissiveSection)

        _, _, fields = describe_class(Root)
        constraints = {field.field_name: field.constraints for field in fields}

        assert "finite" in constraints["inheriting.ratio"]
        assert "finite" not in constraints["own.ratio"]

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
        with pytest.raises(
            ValueError,
            match=(
                r"cyclic nested configuration: "
                r"_CyclicRoot -> _CyclicSection -> _CyclicRoot"
            ),
        ):
            describe_class(_CyclicRoot)

    def test_env_example_cycle_raises_instead_of_recursing(self) -> None:
        with pytest.raises(
            ValueError,
            match=(
                r"cyclic nested configuration: "
                r"_CyclicRoot -> _CyclicSection -> _CyclicRoot"
            ),
        ):
            _CyclicRoot.generate_env_example()

    def test_describe_does_not_emit_get_fields_only_unloadable_rows(self) -> None:
        """Describe must agree with runtime loading and never emit get_fields()-only rows."""

        class OverriddenSection(DotEnvConfig):
            env_prefix = "APP_SEC_"
            port: int = Field(default=10)

            @classmethod
            def get_fields(cls) -> dict[str, tuple[type, FieldInfo]]:
                fields = super().get_fields()
                fields["section_only"] = (str, FieldInfo(default="ghost"))
                return fields

        class OverriddenRoot(DotEnvConfig):
            env_prefix = "APP_"
            host: str = Field(default="localhost")
            section: OverriddenSection = Field(default_factory=OverriddenSection)

            @classmethod
            def get_fields(cls) -> dict[str, tuple[type, FieldInfo]]:
                fields = super().get_fields()
                fields["documented_only"] = (str, FieldInfo(default="ghost"))
                return fields

        # Public get_fields() keeps the subclass override; runtime loading ignores it.
        assert "documented_only" in OverriddenRoot.get_fields()
        assert "section_only" in OverriddenSection.get_fields()

        loaded = OverriddenRoot.load_from_dict(
            {
                "APP_HOST": "prod.internal",
                "APP_SEC_PORT": "99",
                "APP_DOCUMENTED_ONLY": "ignored",
                "APP_SEC_SECTION_ONLY": "ignored",
            }
        )
        assert loaded.host == "prod.internal"
        assert loaded.section.port == 99
        assert not hasattr(loaded, "documented_only")
        assert not hasattr(loaded.section, "section_only")

        described = json.loads(OverriddenRoot.describe(output_format="json"))
        emitted_env_vars = [field["env_var"] for field in described["fields"]]
        assert emitted_env_vars == ["APP_HOST", "APP_SEC_PORT"]

        example = OverriddenRoot.generate_env_example()
        assert "APP_DOCUMENTED_ONLY" not in example
        assert "APP_SEC_SECTION_ONLY" not in example

    def test_emitted_nested_env_vars_load_back_through_both_entry_points(
        self, tmp_path: Path
    ) -> None:
        """Env vars describe()/generate_env_example() emit must load back with non-default values."""

        class CredSection(DotEnvConfig):
            env_prefix = "APP_CRED_"
            username: str = Field(default="unset")
            token: str = Field(default="unset", alias="CRED_TOKEN")

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            host: str = Field(default="unset")
            cred: CredSection = Field(default_factory=CredSection)

        _, _, fields = describe_class(Root)
        emitted = [f.env_var for f in fields]
        assert emitted == ["APP_HOST", "APP_CRED_USERNAME", "CRED_TOKEN"]

        # Non-default values keyed by exactly the emitted env var names, so a
        # failed load cannot be masked by the fields' defaults.
        values = {"APP_HOST": "prod.internal", "APP_CRED_USERNAME": "ci", "CRED_TOKEN": "tok-1"}

        from_dict = Root.load_from_dict(values)
        assert (from_dict.host, from_dict.cred.username, from_dict.cred.token) == (
            "prod.internal",
            "ci",
            "tok-1",
        )

        # Same env vars, this time through a real .env file: the generated
        # example's key names must be the ones a load actually reads.
        (tmp_path / ".env").write_text("\n".join(f"{k}={values[k]}" for k in emitted) + "\n")

        from_env = Root.load(env_dir=tmp_path, read_environ=False, load_local=False)
        assert (from_env.host, from_env.cred.username, from_env.cred.token) == (
            "prod.internal",
            "ci",
            "tok-1",
        )


class _DescribeColor(Enum):
    RED = "red"
    GREEN = "green"


class _DescribeSecretSection(DotEnvConfig):
    env_prefix = "DES_CREDS_"
    token: str = Field(default="nested-plaintext")
    mode: Literal["dev", "prod"] = Field(default="dev")
    level: str = Field(default="debug", choices=["debug", "info"])
    color: _DescribeColor = Field(default=_DescribeColor.RED)


class _DescribePublicSection(DotEnvConfig):
    env_prefix = "DES_PUBLIC_"
    token: str = Field(default="public-plaintext")


class _DescribeSensitiveRoot(DotEnvConfig):
    env_prefix = "DES_"
    creds: _DescribeSecretSection = Field(default_factory=_DescribeSecretSection, sensitive=True)
    public_creds: _DescribePublicSection = Field(default_factory=_DescribePublicSection)


class TestNestedSensitiveSectionDescribe:
    """A section declared sensitive renders every leaf it owns as sensitive."""

    def test_recursive_describe_fields_mask_every_leaf(self) -> None:
        rows = {row.field_name: row for row in _DescribeSensitiveRoot.describe_fields()}

        assert rows["creds.token"].default == "<secret>"
        assert rows["creds.token"].constraints == "sensitive"
        assert rows["creds.mode"].type_name == "Literal[<secret>, <secret>]"
        assert rows["creds.mode"].default == "<secret>"
        assert "choices=[<secret>, <secret>]" in rows["creds.level"].constraints
        assert "sensitive" in rows["creds.level"].constraints
        assert rows["creds.color"].type_name == "_DescribeColor (<secret>, <secret>)"
        assert "choices: <secret>, <secret>" in rows["creds.color"].constraints
        # A public sibling and the section class on its own stay readable.
        assert rows["public_creds.token"].default == '"public-plaintext"'
        standalone = {row.field_name: row for row in _DescribeSecretSection.describe_fields()}
        assert standalone["token"].default == '"nested-plaintext"'

    def test_describe_output_never_echoes_the_sensitive_leaves(self) -> None:
        output = _DescribeSensitiveRoot.describe(truncate=False, line_ending="\n")

        for secret in ("nested-plaintext", '"dev"', '"prod"', "debug", "info", "green"):
            assert secret not in output
        assert "public-plaintext" in output
        assert output.count("<secret>") >= 3

    def test_shallow_describe_masks_the_section_row(self) -> None:
        rows = {
            row.field_name: row
            for row in describe_class(_DescribeSensitiveRoot, recursive=False)[2]
        }

        assert rows["creds"].default == "<secret>"
        assert rows["creds"].constraints == "sensitive"
        assert rows["public_creds"].default != "<secret>"

    def test_optional_and_multi_level_sections_mask_at_every_depth(self) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "DES_DEEP_INNER_"
            token: str = Field(default="deep-plaintext")

        class Middle(DotEnvConfig):
            inner: Inner = Field(default_factory=Inner)

        class Root(DotEnvConfig):
            env_prefix = "DES_DEEP_"
            middle: Middle | None = Field(default=None, sensitive=True)

        rows = {row.field_name: row for row in describe_class(Root)[2]}

        assert rows["middle.inner.token"].default == "<secret>"
        assert "sensitive" in rows["middle.inner.token"].constraints
        assert "deep-plaintext" not in Root.describe(truncate=False)

    def test_generate_env_example_masks_and_marks_every_leaf(self) -> None:
        example = _DescribeSensitiveRoot.generate_env_example(line_ending="\n")

        assert "# DES_CREDS_TOKEN=your_secret_here" in example
        assert "Literal[<secret>, <secret>]" in example
        assert "_DescribeColor (<secret>, <secret>)" in example
        assert "choices=[<secret>, <secret>], sensitive" in example
        assert "nested-plaintext" not in example
        assert '# DES_PUBLIC_TOKEN="public-plaintext"' in example

    def test_generate_env_example_recursive_false_masks_the_container_row(self) -> None:
        example = _DescribeSensitiveRoot.generate_env_example(recursive=False, line_ending="\n")

        assert "# DES_CREDS=your_secret_here" in example
        assert "DES_CREDS_TOKEN" not in example


class TestGroupedSectionMarkdown:
    """group_by_section splits nested leaves into their own Markdown tables."""

    def test_root_fields_and_each_nested_section_get_their_own_table(self) -> None:
        output = Outer.describe(output_format="markdown", group_by_section=True, line_ending="\n")
        lines = output.splitlines()

        assert lines[0] == "## Outer (prefix: `APP_`)"
        assert "### Section: section" in lines
        assert output.count("| ENV Variable |") == 2

        subheading = lines.index("### Section: section")
        root_row = next(line for line in lines if r"APP\_NAME" in line)
        nested_rows = [line for line in lines if r"APP\_SECTION\_" in line]
        assert lines.index(root_row) < subheading
        assert all(lines.index(row) > subheading for row in nested_rows)

    def test_section_subheading_is_one_level_below_the_root(self) -> None:
        output = Outer.describe(
            output_format="markdown", heading_level=1, group_by_section=True, line_ending="\n"
        )

        assert output.startswith("# Outer")
        assert "\n## Section: section\n" in output

    def test_deeply_nested_section_path_is_escaped_in_the_subheading(self) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "APP_INNER_"
            value: int = Field(default=1)

        class Middle(DotEnvConfig):
            env_prefix = "APP_MIDDLE_"
            inner_section: Inner = Field(default_factory=Inner)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            middle_section: Middle = Field(default_factory=Middle)

        output = Root.describe(output_format="markdown", group_by_section=True, line_ending="\n")

        assert r"### Section: middle\_section\.inner\_section" in output
        assert output.count("| ENV Variable |") == 1

    def test_config_with_only_nested_fields_skips_the_empty_root_table(self) -> None:
        class Wrapper(DotEnvConfig):
            env_prefix = "APP_"
            section: Section = Field(default_factory=Section)

        output = Wrapper.describe(output_format="markdown", group_by_section=True, line_ending="\n")
        lines = output.splitlines()

        assert lines[0].startswith("## Wrapper")
        assert lines[1] == ""
        assert lines[2] == "### Section: section"
        assert output.count("| ENV Variable |") == 1

    def test_recursive_false_keeps_the_single_opaque_table(self) -> None:
        output = Outer.describe(
            output_format="markdown", recursive=False, group_by_section=True, line_ending="\n"
        )

        assert "Section:" not in output
        assert output.count("| ENV Variable |") == 1
        assert r"APP\_SECTION" in output

    def test_dotenv_grouping_emits_one_banner_per_nested_section(self) -> None:
        grouped = Outer.describe(output_format="dotenv", group_by_section=True, line_ending="\n")
        ungrouped = Outer.describe(output_format="dotenv", line_ending="\n")

        assert grouped.count("# Section: section") == 1
        assert grouped.index("# Section: section") < grouped.index("# APP_SECTION_PORT")
        assert grouped.index("# Section: section") > grouped.index("# APP_NAME")
        assert grouped.replace("# Section: section\n\n", "") == ungrouped

    def test_root_group_precedes_sections_when_a_nested_section_is_declared_first(self) -> None:
        class NestedFirst(DotEnvConfig):
            env_prefix = "APP_"
            section: Section = Field(default_factory=Section)
            last: int = Field(default=2)

        markdown = NestedFirst.describe(
            output_format="markdown", group_by_section=True, line_ending="\n"
        )
        dotenv = NestedFirst.describe(
            output_format="dotenv", group_by_section=True, line_ending="\n"
        )

        assert markdown.index(r"APP\_LAST") < markdown.index("### Section: section")
        assert dotenv.index("# APP_LAST") < dotenv.index("# Section: section")

    def test_interleaved_top_level_fields_stay_in_one_root_group(self) -> None:
        class Interleaved(DotEnvConfig):
            env_prefix = "APP_"
            first: int = Field(default=1)
            section: Section = Field(default_factory=Section)
            last: int = Field(default=2)

        markdown = Interleaved.describe(
            output_format="markdown", group_by_section=True, line_ending="\n"
        )
        root_table = markdown.split("### Section: section")[0]

        assert markdown.count("| ENV Variable |") == 2
        assert r"APP\_FIRST" in root_table
        assert r"APP\_LAST" in root_table

        dotenv = Interleaved.describe(
            output_format="dotenv", group_by_section=True, line_ending="\n"
        )
        assert dotenv.index("# APP_FIRST") < dotenv.index("# Section: section")
        assert dotenv.index("# APP_LAST") < dotenv.index("# Section: section")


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

    def test_true_forces_path_default_truncation_in_every_format(self) -> None:
        path = Path("/tmp") / ("segment-" + "x" * 40)

        class Config(DotEnvConfig):
            data_dir: Path = Field(default=path)

        for output_format in ("table", "markdown", "json", "dotenv", "html"):
            output = Config.describe(output_format=output_format, truncate=True)
            assert str(path) not in output, output_format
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

    def test_truncated_dotenv_quoted_dsn_and_path_remain_parseable(self, tmp_path: Path) -> None:
        """Truncating quoted DSN and Path defaults must keep emitted dotenv lines parseable."""

        class DsnChoice(Enum):
            PROD = PostgresDsn("postgresql://user:secret@localhost:5432/" + "x" * 40)

        class Config(DotEnvConfig):
            dsn: PostgresDsn = Field(
                default=PostgresDsn("postgresql://user:secret@localhost:5432/" + "x" * 40)
            )
            enum_dsn: DsnChoice = Field(default=DsnChoice.PROD)
            quoted_path_early: Path = Field(
                default=Path("/srv/dir #1/" + "segment-" * 6 + "file.txt")
            )
            quoted_path_late: Path = Field(default=Path("/srv/" + "segment-" * 6 + "file #1.txt"))

        dotenv_output = Config.describe(output_format="dotenv", truncate=True)
        assert "secret" not in dotenv_output

        expected_keys = ("DSN", "ENUM_DSN", "QUOTED_PATH_EARLY", "QUOTED_PATH_LATE")
        uncommented = [
            line[2:]
            for line in dotenv_output.splitlines()
            if any(line.startswith(f"# {key}=") for key in expected_keys)
        ]
        assert len(uncommented) == len(expected_keys)

        (tmp_path / ".env").write_text("\n".join(uncommented) + "\n", encoding="utf-8")
        layer = read_env_files(env_dir=tmp_path, read_environ=False, load_local=False)

        assert set(layer.values) == set(expected_keys)
        for key in expected_keys:
            assert layer.values[key].endswith("..."), key
        assert layer.values["QUOTED_PATH_EARLY"].startswith("/srv/dir #1/")
        assert "secret" not in layer.values["DSN"]
        assert "secret" not in layer.values["ENUM_DSN"]

    def test_describe_class_dotenv_defaults_to_untruncated(self, tmp_path: Path) -> None:
        """Lower-level describe_class(..., dotenv=True) matches public dotenv untruncated default."""
        long_path = Path("/srv/dir#1/" + "segment-" * 6 + "file.txt")

        class Config(DotEnvConfig):
            dsn: PostgresDsn = Field(
                default=PostgresDsn("postgresql://user:secret@localhost:5432/" + "x" * 40)
            )
            data_dir: Path = Field(default=long_path)

        _, _, fields = describe_class(Config, dotenv=True)
        _, _, explicit_full = describe_class(Config, truncate=False, dotenv=True)

        assert [f.default for f in fields] == [f.default for f in explicit_full]

        dotenv_output = Config.describe(output_format="dotenv", line_ending="\n")
        uncommented = [
            line[2:]
            for line in dotenv_output.splitlines()
            if line.startswith(("# DSN=", "# DATA_DIR="))
        ]
        (tmp_path / ".env").write_text("\n".join(uncommented) + "\n", encoding="utf-8")
        layer = read_env_files(env_dir=tmp_path, read_environ=False, load_local=False)

        assert layer.values["DATA_DIR"] == str(long_path)
        assert layer.values["DSN"] == "postgresql://user:***@localhost:5432/" + "x" * 40

    def test_default_table_keeps_full_nested_env_vars_while_truncating_values(self) -> None:
        """Default table keeps full env-var identifiers so nested leaves do not collide."""

        class PoolSettings(DotEnvConfig):
            env_prefix = "APP_DATABASE_CONNECTION_POOL_"
            max_overflow_size: int = Field(default=10, description="d" * 60)
            max_overflow_size_retries: str = Field(default="v" * 40, description="e" * 60)

        class AppConfig(DotEnvConfig):
            env_prefix = "APP_"
            pool: PoolSettings = Field(default_factory=PoolSettings)

        output = AppConfig.describe()

        col0_cells = [
            line.split("|")[1].strip()
            for line in output.splitlines()
            if line.startswith("|") and not line.startswith("| ENV Variable")
        ]
        assert col0_cells == [
            "APP_DATABASE_CONNECTION_POOL_MAX_OVERFLOW_SIZE",
            "APP_DATABASE_CONNECTION_POOL_MAX_OVERFLOW_SIZE_RETRIES",
        ]
        assert "d" * 60 not in output
        assert "v" * 40 not in output
        assert "..." in output


class HealthState(Enum):
    """Enum reached through an alias in the assembled config below."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"


type EndpointMode = Literal["push", "poll"]
type RetryCount = Literal[3, 5]
type HealthStateAlias = HealthState
type ReportingKey = SecretStr


class TelemetrySection(DotEnvConfig):
    """Declares no policies, so it inherits all three from the root."""

    env_prefix = "ASSEMBLY_TELEMETRY_"
    retries: RetryCount = Field(default=3)
    mode: EndpointMode = Field(default="poll")
    state: HealthStateAlias = Field(default=HealthState.HEALTHY)
    api_key: ReportingKey = Field(min_length=8)


type TelemetrySectionAlias = TelemetrySection


class BillingSection(DotEnvConfig):
    """Overrides strip_strings and inherits the other two policies."""

    env_prefix = "ASSEMBLY_BILLING_"
    strip_strings = False

    plan: str = Field(default="free")
    api_key: ReportingKey = Field(min_length=8)
    template: str = Field(default="${BASE}/v1")


type BillingSectionAlias = BillingSection


class AssemblyDescribeApp(DotEnvConfig):
    """Root with every section policy non-default, hosting aliased sections."""

    env_prefix = "ASSEMBLY_"
    strip_strings = True
    url_unquote_secrets = False
    interpolate_values = False

    mode: EndpointMode = Field(default="poll")
    telemetry: TelemetrySectionAlias = Field(default_factory=TelemetrySection)
    billing: BillingSectionAlias = Field(default_factory=BillingSection)


class TestAssembledAliasedSectionsDescribe:
    """describe() and generate_env_example() render the fully assembled
    composition: PEP 695 aliases on nested sections and Literal/Enum/SecretStr
    field types, with inherited and overridden section policies.
    """

    def test_recursive_describe_expands_aliased_sections_with_policies(self) -> None:
        _, _, fields = describe_class(AssemblyDescribeApp)

        assert [f.field_name for f in fields] == [
            "mode",
            "telemetry.retries",
            "telemetry.mode",
            "telemetry.state",
            "telemetry.api_key",
            "billing.plan",
            "billing.api_key",
            "billing.template",
        ]

        rows = {f.field_name: f for f in fields}
        # Aliased field types render expanded, like their underlying types.
        assert rows["telemetry.retries"].type_name == "Literal[3, 5]"
        assert rows["telemetry.state"].type_name == "HealthState (healthy, degraded)"
        assert rows["telemetry.api_key"].type_name == "SecretStr"

        # The inheriting section shows every root policy...
        assert "strip" in rows["telemetry.mode"].constraints
        assert "url_unquote=False" in rows["telemetry.api_key"].constraints
        assert "interpolate=False" in rows["telemetry.mode"].constraints
        # ...the overriding section shows only the two it inherits.
        assert "strip" not in rows["billing.plan"].constraints
        assert "url_unquote=False" in rows["billing.api_key"].constraints
        assert "interpolate=False" in rows["billing.template"].constraints

    def test_shallow_describe_keeps_aliased_sections_opaque(self) -> None:
        _, _, fields = describe_class(AssemblyDescribeApp, recursive=False)

        assert [f.field_name for f in fields] == ["mode", "telemetry", "billing"]
        assert [f.type_name for f in fields] == [
            "Literal[push, poll]",
            "TelemetrySection",
            "BillingSection",
        ]
        # The root's own Literal[str] leaf keeps its real markers; the two
        # section rows stay section-only, with no leaf policy leakage.
        assert "strip" in fields[0].constraints
        for row in fields[1:]:
            assert row.constraints == "-"

    def test_public_describe_json_renders_the_assembled_tree(self) -> None:
        output = AssemblyDescribeApp.describe(output_format="json")

        data = json.loads(output)
        assert [f["field_name"] for f in data["fields"]] == [
            "mode",
            "telemetry.retries",
            "telemetry.mode",
            "telemetry.state",
            "telemetry.api_key",
            "billing.plan",
            "billing.api_key",
            "billing.template",
        ]
        assert data["fields"][1]["type_name"] == "Literal[3, 5]"

    def test_env_example_renders_aliased_sections_and_masks_secrets(self) -> None:
        example = AssemblyDescribeApp.generate_env_example()

        assert "# All variables prefixed with: ASSEMBLY_" in example
        # Non-string Literal and Enum defaults render as their values.
        assert "# ASSEMBLY_TELEMETRY_RETRIES=3" in example
        assert "# ASSEMBLY_TELEMETRY_STATE=healthy" in example
        # Required aliased secrets render as an uncommented placeholder...
        assert "\nASSEMBLY_TELEMETRY_API_KEY=\n" in example
        # ...and the policy markers reach the example's constraint comments.
        assert "# Type: Literal[3, 5] | Constraints: interpolate=False" in example
        assert (
            "# Type: SecretStr | Constraints: min_length=8, strip, interpolate=False, url_unquote=False"
            in example
        )
        assert (
            "# Type: SecretStr | Constraints: min_length=8, interpolate=False, url_unquote=False"
            in example
        )
        # The overriding section keeps its inherited interpolation opt-out.
        assert '# ASSEMBLY_BILLING_TEMPLATE="${BASE}/v1"' in example


class _TierSection(DotEnvConfig):
    env_prefix = "APP_TIER_"
    tier: Literal["Dev", "Prod"] = Field(
        default="dev",
        alias=["APP_TIER_NEW", "APP_TIER_OLD"],
        case_sensitive=False,
    )
    token: SecretStr = Field(alias=["APP_TIER_NEW_TOKEN", "APP_TIER_OLD_TOKEN"])


class _MetricsSection(DotEnvConfig):
    env_prefix = "APP_METRICS_"
    launch: date = Field(ge=date(2020, 1, 1), le=date(2030, 1, 1))
    ratio: float = Field(default=0.5, ge=0.0, le=1.0)


class FeatureApp(DotEnvConfig):
    """A root combining every assembled feature: an optional section holding a
    multi-alias case-insensitive leaf and a required secret, plus a plain
    section with a temporally bounded date and a finite float."""

    env_prefix = "APP_"
    allow_non_finite = False
    service: _TierSection | None = Field(default=None)
    metrics: _MetricsSection = Field(default_factory=_MetricsSection)


class TestAssembledTypeFeaturesDescribe:
    """describe() flattens the fully assembled feature combination: optional
    and plain sections, multi-alias case-insensitive leaves, temporal bounds,
    and the inherited finiteness policy, all under the pinned 8-key JSON
    schema."""

    def test_recursive_describe_flattens_every_feature_leaf(self) -> None:
        _, _, fields = describe_class(FeatureApp)

        assert [f.field_name for f in fields] == [
            "service.tier",
            "service.token",
            "metrics.launch",
            "metrics.ratio",
        ]
        by_name = {f.field_name: f for f in fields}

        assert by_name["service.tier"].env_var == "APP_TIER_NEW"
        assert by_name["service.tier"].type_name == "Literal[Dev, Prod]"
        # A Literal names its members in the type column, so only the
        # case-insensitivity marker and the fallback aliases remain.
        assert (
            by_name["service.tier"].constraints == "case_insensitive, fallback_aliases=APP_TIER_OLD"
        )
        assert by_name["service.token"].env_var == "APP_TIER_NEW_TOKEN"
        assert by_name["metrics.launch"].type_name == "date"
        assert by_name["metrics.launch"].constraints == "ge=2020-01-01, le=2030-01-01"
        assert by_name["metrics.ratio"].constraints == "ge=0.0, le=1.0, finite"

    def test_required_flag_distinguishes_optional_sections_from_plain_ones(self) -> None:
        _, _, fields = describe_class(FeatureApp)
        required = {f.field_name: f.required for f in fields}

        # Leaves of the optional section are never required, even the ones
        # declared with a bare `Field()`; the plain section's required date
        # leaf stays required.
        assert required == {
            "service.tier": False,
            "service.token": False,
            "metrics.launch": True,
            "metrics.ratio": False,
        }

    def test_required_optional_section_with_required_leaf_surfaces_requiredness(self) -> None:
        class Sec(DotEnvConfig):
            env_prefix = "REQ_SEC_"
            host: str = Field()
            port: int = Field(default=5432)

        class AbsentableApp(DotEnvConfig):
            section: Sec | None = Field()

        class RequiredApp(DotEnvConfig):
            section: Sec | None = Field(...)

        # Absentable optional section: all leaves non-required and commented in .env.example.
        absent_json = json.loads(AbsentableApp.describe(output_format="json"))["fields"]
        assert [(f["field_name"], f["required"]) for f in absent_json] == [
            ("section.host", False),
            ("section.port", False),
        ]
        absent_dotenv = AbsentableApp.generate_env_example()
        assert "# REQ_SEC_HOST=" in absent_dotenv
        assert "\nREQ_SEC_HOST=" not in absent_dotenv

        # Explicitly required optional section: required leaf is required and uncommented;
        # defaulted leaf stays non-required and commented.
        specs = list(RequiredApp.iter_fields())
        assert [(s.dotted_name, s.required, s.required_section_activation) for s in specs] == [
            ("section.host", True, ()),
            ("section.port", False, ()),
        ]
        req_json = json.loads(RequiredApp.describe(output_format="json"))["fields"]
        assert [(f["field_name"], f["required"], f["constraints"]) for f in req_json] == [
            ("section.host", True, "-"),
            ("section.port", False, "-"),
        ]
        req_dotenv = RequiredApp.generate_env_example()
        assert "\nREQ_SEC_HOST=\n" in req_dotenv
        assert "# REQ_SEC_PORT=5432" in req_dotenv

    def test_required_optional_section_with_all_defaulted_leaves_surfaces_activation(self) -> None:
        class AllDefaultSec(DotEnvConfig):
            env_prefix = "ALL_DEF_"
            host: str = Field(default="localhost")
            port: int = Field(default=5432)

        class App(DotEnvConfig):
            section: AllDefaultSec | None = Field(...)

        specs = list(App.iter_fields())
        assert [(s.dotted_name, s.required, s.required_section_activation) for s in specs] == [
            ("section.host", False, ("section",)),
            ("section.port", False, ("section",)),
        ]
        json_fields = json.loads(App.describe(output_format="json"))["fields"]
        assert [(f["field_name"], f["required"], f["constraints"]) for f in json_fields] == [
            ("section.host", False, "activates required section 'section'"),
            ("section.port", False, "activates required section 'section'"),
        ]
        dotenv_out = App.generate_env_example()
        assert "activates required section 'section'" in dotenv_out
        assert '# ALL_DEF_HOST="localhost"' in dotenv_out
        assert "# ALL_DEF_PORT=5432" in dotenv_out

    def test_required_inner_section_under_absentable_outer_stays_non_required(self) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "NESTED_INNER_"
            host: str = Field()
            port: int = Field(default=5432)

        class Outer(DotEnvConfig):
            env_prefix = "NESTED_OUTER_"
            inner: Inner | None = Field(...)

        class App(DotEnvConfig):
            outer: Outer | None = Field()

        specs = list(App.iter_fields())
        assert [
            (s.dotted_name, s.required, s.optional_sections, s.required_section_activation)
            for s in specs
        ] == [
            ("outer.inner.host", False, ("outer",), ()),
            ("outer.inner.port", False, ("outer",), ()),
        ]
        json_fields = json.loads(App.describe(output_format="json"))["fields"]
        assert [(f["field_name"], f["required"], f["constraints"]) for f in json_fields] == [
            ("outer.inner.host", False, "-"),
            ("outer.inner.port", False, "-"),
        ]
        dotenv_out = App.generate_env_example()
        assert "# NESTED_INNER_HOST=" in dotenv_out
        assert "\nNESTED_INNER_HOST=" not in dotenv_out

    def test_shallow_describe_keeps_both_sections_opaque(self) -> None:
        _, _, fields = describe_class(FeatureApp, recursive=False)

        assert [f.field_name for f in fields] == ["service", "metrics"]
        assert all(f.constraints == "-" for f in fields)

    def test_json_output_keeps_the_existing_8_key_schema(self) -> None:
        data = json.loads(FeatureApp.describe(output_format="json"))

        assert [f["field_name"] for f in data["fields"]] == [
            "service.tier",
            "service.token",
            "metrics.launch",
            "metrics.ratio",
        ]
        for row in data["fields"]:
            assert set(row) == {
                "env_var",
                "field_name",
                "type_name",
                "required",
                "default",
                "description",
                "constraints",
                "separator",
            }


class TestNestedExampleRendering:
    """A nested leaf's declared example reaches its flattened row."""

    @staticmethod
    def _outer_with_documented_leaf() -> type[DotEnvConfig]:
        class DocumentedSection(DotEnvConfig):
            env_prefix = "APP_SECTION_"
            api_url: str = Field(default="https://localhost", example="https://api.example.com")

        class DocumentedOuter(DotEnvConfig):
            env_prefix = "APP_"
            name: str = Field(default="outer")
            section: DocumentedSection = Field(default_factory=DocumentedSection)

        return DocumentedOuter

    def test_nested_example_renders_in_the_leaves_json_entry(self) -> None:
        outer = self._outer_with_documented_leaf()

        fields = {
            field["field_name"]: field
            for field in json.loads(outer.describe(output_format="json"))["fields"]
        }

        assert fields["section.api_url"]["env_var"] == "APP_SECTION_API_URL"
        assert fields["section.api_url"]["example"] == "https://api.example.com"
        assert "example" not in fields["name"]

    def test_nested_example_drives_the_display_column_and_row(self) -> None:
        outer = self._outer_with_documented_leaf()

        output = outer.describe(output_format="table")
        rows: dict[str, list[str]] = {}
        for line in output.splitlines():
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if cells and cells[0] in ("APP_NAME", "APP_SECTION_API_URL"):
                rows[cells[0]] = cells

        assert "| Example" in output
        assert rows["APP_SECTION_API_URL"][-1] == "https://api.example.com"
        assert rows["APP_NAME"][-1] == "-"

    @pytest.mark.parametrize(
        ("output_format", "header"),
        [("markdown", "| Example |"), ("html", "<th>Example</th>")],
    )
    def test_nested_example_adds_the_column_header(
        self, output_format: Literal["markdown", "html"], header: str
    ) -> None:
        outer = self._outer_with_documented_leaf()

        assert header in outer.describe(output_format=output_format)

    def test_no_column_when_neither_level_declares_an_example(self) -> None:
        assert "Example" not in Outer.describe(output_format="table")


class TestMarkdownControlsWithOptionalSectionsAndTypeFeatures:
    """Markdown heading/section controls preserve constraints, examples, and requiredness."""

    def test_describe_configs_markdown_grouped_sections_with_examples_and_constraints(self) -> None:
        def _normalize(value: str, _ctx: object) -> str:
            return value

        class AbsentableOpt(DotEnvConfig):
            env_prefix = "MD_OPT_"
            tier: Literal["Dev", "Prod"] = Field(
                default="Dev",
                alias=["MD_TIER_NEW", "MD_TIER_OLD"],
                case_sensitive=False,
                example="Prod",
                validator=_normalize,
            )

        class RequiredAllDefaulted(DotEnvConfig):
            env_prefix = "MD_ACT_"
            launch: date = Field(
                default=date(2025, 6, 1),
                ge=date(2020, 1, 1),
                le=date(2030, 1, 1),
            )
            ratio: float = Field(default=0.5, finite=True)

        class ServiceA(DotEnvConfig):
            env_prefix = "MD_A_"
            name: str = Field(default="svc")
            opt: AbsentableOpt | None = Field(default=None)

        class ServiceB(DotEnvConfig):
            env_prefix = "MD_B_"
            activation: RequiredAllDefaulted | None = Field(...)

        markdown = describe_configs(
            [ServiceA, ServiceB],
            output_format="markdown",
            line_ending="\n",
            heading_level=3,
            group_by_section=True,
            include_validators=False,
            truncate=False,
        )

        # Heading hierarchy: root at ###, grouped sections at ####.
        assert "### ServiceA (prefix: `MD_A_`)" in markdown
        assert "#### Section: opt" in markdown
        assert "### ServiceB (prefix: `MD_B_`)" in markdown
        assert "#### Section: activation" in markdown

        # Section `opt` declares an example so its table gets the Example column;
        # `ServiceA`'s root table and `activation` do not.
        assert "| Example |" in markdown
        assert "`Prod`" in markdown

        # Field constraints are preserved while validator names are omitted.
        assert "validator=" not in markdown
        assert "`case_insensitive, fallback_aliases=MD_TIER_OLD`" in markdown
        assert "ge=2020-01-01, le=2030-01-01" in markdown
        assert r"ge=2020\-01\-01" not in markdown
        assert "finite" in markdown
        assert "activates required section 'activation'" in markdown
