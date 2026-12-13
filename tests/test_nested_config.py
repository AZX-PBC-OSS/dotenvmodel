"""Tests for nested DotEnvConfig fields (a config field whose type is itself
a DotEnvConfig subclass, e.g. `oidc: OIDCSettings = Field(default_factory=OIDCSettings)`).

Regression coverage for a bug where a nested config's own declared field
defaults silently resolved to None: the metaclass resets every field's
class attribute to None at class-definition time (to avoid sharing mutable
FieldInfo objects across instances) and relies on _load_fields() being
called at instantiation to repopulate them. A nested field's default_factory
bare-constructs the nested class without ever calling _load_fields() on it,
so every one of its fields stayed at that reset-to-None class attribute.
"""

import math
import types
from datetime import date
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Optional

import pytest

from dotenvmodel import DotEnvConfig, Field, LoadParams, Required, SecretStr
from dotenvmodel.exceptions import (
    ConstraintViolationError,
    MissingFieldError,
    MultipleValidationErrors,
    TypeCoercionError,
)


class Nested(DotEnvConfig):
    env_prefix = "APP_NESTED_"
    port: int = Field(default=10, ge=1, le=100)
    name: str = Field(default="nested-default")
    enabled: bool = Field(default=True)


class Outer(DotEnvConfig):
    env_prefix = "APP_"
    top: str = Field(default="top-default")
    nested: Nested = Field(default_factory=Nested)


type MaybeNestedSection = Nested | None


class OuterOptional(DotEnvConfig):
    """A root holding `Nested` as an optional section."""

    env_prefix = "APP_"
    nested: Nested | None = Field(default=None)


_NESTED_LEAVES = ("APP_NESTED_PORT", "APP_NESTED_NAME", "APP_NESTED_ENABLED")


def _clear_ambient_nested_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove ambient `Nested` variables so an environment load sees only the test's."""
    for env_var in _NESTED_LEAVES:
        monkeypatch.delenv(env_var, raising=False)


class TestNestedConfigDefaults:
    def test_load_from_dict_resolves_nested_defaults(self) -> None:
        config = Outer.load_from_dict({})

        assert config.top == "top-default"
        assert config.nested.port == 10
        assert config.nested.name == "nested-default"
        assert config.nested.enabled is True

    def test_load_resolves_nested_defaults_with_empty_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("APP_TOP", raising=False)
        monkeypatch.delenv("APP_NESTED_PORT", raising=False)
        monkeypatch.delenv("APP_NESTED_NAME", raising=False)
        monkeypatch.delenv("APP_NESTED_ENABLED", raising=False)

        config = Outer.load()

        assert config.nested.port == 10
        assert config.nested.name == "nested-default"
        assert config.nested.enabled is True

    def test_nested_default_is_a_real_instance_not_none(self) -> None:
        config = Outer.load_from_dict({})

        assert isinstance(config.nested, Nested)
        assert config.nested.port is not None
        assert config.nested.name is not None
        assert config.nested.enabled is not None

    def test_loaded_nested_section_reports_its_own_load_state(self) -> None:
        """A loaded section is its own loaded instance with leaf-local provenance."""
        config = Outer.load_from_dict({"APP_TOP": "x", "APP_NESTED_NAME": "y"})

        assert config.is_loaded is True
        assert config.nested.is_loaded is True
        # The section container belongs to the parent's schema, not its
        # provenance; the section fields appear only in the section's map.
        assert dict(config.field_sources) == {"top": "dict"}
        assert config.fields_set == frozenset({"top"})
        assert dict(config.nested.field_sources) == {
            "port": "default",
            "name": "dict",
            "enabled": "default",
        }
        assert config.nested.fields_set == frozenset({"name"})


class TestNestedConfigOverrides:
    def test_env_var_with_nested_prefix_overrides_default(self) -> None:
        config = Outer.load_from_dict({"APP_NESTED_PORT": "55"})

        assert config.nested.port == 55
        # Sibling nested fields keep their own defaults
        assert config.nested.name == "nested-default"

    def test_nested_prefix_is_independent_of_parent_prefix(self) -> None:
        config = Outer.load_from_dict({"APP_TOP": "override", "APP_NESTED_NAME": "override-nested"})

        assert config.top == "override"
        assert config.nested.name == "override-nested"

    def test_env_var_named_after_outer_field_does_not_override_nested(self) -> None:
        # Setting "APP_NESTED" (the outer field's own env var name) should
        # not be interpreted as a value for the nested config as a whole —
        # nested configs are never scalar-coerced.
        config = Outer.load_from_dict({"APP_NESTED": "not-a-real-value"})

        assert isinstance(config.nested, Nested)
        assert config.nested.port == 10

    def test_dotted_nested_key_is_silently_ignored(self) -> None:
        # Dotted describe() identities ("nested.port") are not accepted
        # load_from_dict() keys; they are silently ignored rather than
        # overriding the nested leaf.
        class OuterWithPort(DotEnvConfig):
            env_prefix = "APP_"
            port: int = Field(default=20)
            nested: Nested = Field(default_factory=Nested)

        config = OuterWithPort.load_from_dict({"nested.port": "55"})

        assert config.port == 20
        assert config.nested.port == 10

    def test_same_nested_class_can_load_into_sibling_fields(self) -> None:
        """Cycle detection tracks the active path, not classes seen anywhere."""

        class Siblings(DotEnvConfig):
            left: Nested = Field(default_factory=Nested)
            right: Nested = Field(default_factory=Nested)

        config = Siblings.load_from_dict({"APP_NESTED_PORT": "55"})

        assert config.left is not config.right
        assert config.left.port == 55
        assert config.right.port == 55

    def test_bare_shared_field_name_sets_both_parent_and_nested_levels(self) -> None:
        # A bare Python field name ("port") resolves independently in the parent
        # and every nested section, setting both to the supplied non-default value.
        class OuterWithPort(DotEnvConfig):
            env_prefix = "APP_"
            port: int = Field(default=20)
            nested: Nested = Field(default_factory=Nested)

        config = OuterWithPort.load_from_dict({"port": "55"})

        assert config.port == 55
        assert config.nested.port == 55


class TestNestedConfigValidation:
    def test_invalid_nested_field_raises_constraint_violation(self) -> None:
        with pytest.raises(ConstraintViolationError):
            Outer.load_from_dict({"APP_NESTED_PORT": "999"})

    def test_invalid_nested_and_outer_field_aggregate_into_multiple_errors(self) -> None:
        class OuterWithConstraint(DotEnvConfig):
            env_prefix = "APP_"
            top: int = Field(default=1, ge=1, le=10)
            nested: Nested = Field(default_factory=Nested)

        with pytest.raises(MultipleValidationErrors) as exc_info:
            OuterWithConstraint.load_from_dict({"APP_TOP": "999", "APP_NESTED_PORT": "999"})

        assert len(exc_info.value.errors) == 2
        field_names = {e.field_name for e in exc_info.value.errors}
        assert field_names == {"top", "port"}

    def test_validate_false_skips_nested_validation(self) -> None:
        config = Outer.load_from_dict({"APP_NESTED_PORT": "999"}, validate=False)

        assert config.nested.port == 999

    def test_multiple_invalid_fields_within_single_nested_config_aggregate(self) -> None:
        # Exercises the `except MultipleValidationErrors` branch in
        # _load_fields specifically: a single nested config raising its
        # own MultipleValidationErrors (>=2 bad fields inside ONE nested
        # instance) must be caught and flattened into the parent's error
        # list, not just two independent single-field ValidationErrors
        # bubbling from two different fields (that's a different code path
        # — see test_invalid_nested_and_outer_field_aggregate_into_multiple_errors).
        class TwoConstrainedFields(DotEnvConfig):
            env_prefix = "APP_TWO_"
            a: int = Field(default=1, ge=1, le=10)
            b: int = Field(default=1, ge=1, le=10)

        class OuterWithTwoConstrainedNested(DotEnvConfig):
            env_prefix = "APP_"
            nested: TwoConstrainedFields = Field(default_factory=TwoConstrainedFields)

        with pytest.raises(MultipleValidationErrors) as exc_info:
            OuterWithTwoConstrainedNested.load_from_dict({"APP_TWO_A": "999", "APP_TWO_B": "999"})

        assert len(exc_info.value.errors) == 2
        field_names = {e.field_name for e in exc_info.value.errors}
        assert field_names == {"a", "b"}


class TestOptionalNestedConfigActivation:
    """An `Optional[Nested]` section loads only when one of its leaves has a value.

    The section is not an environment variable itself: its own recursion decides
    presence, so a leaf set anywhere below it — under any alias, at any depth —
    activates the whole section, and an absent/blank section deactivates to its
    declared default or `None` instead of silently discarding values.
    """

    def test_activates_when_a_leaf_is_set_in_the_dict_source(self) -> None:
        config = OuterOptional.load_from_dict({"APP_NESTED_PORT": "55"})

        assert isinstance(config.nested, Nested)
        assert config.nested.port == 55
        # Sibling leaves of the now-active section keep their own defaults.
        assert config.nested.name == "nested-default"

    def test_stays_none_when_no_leaf_is_set(self) -> None:
        assert OuterOptional.load_from_dict({}).nested is None

    def test_the_sections_own_variable_does_not_activate_it(self) -> None:
        config = OuterOptional.load_from_dict({"APP_NESTED": "not-a-section-value"})

        assert config.nested is None

    @pytest.mark.parametrize("raw", ["", "   ", "\t\n"], ids=["empty", "spaces", "control"])
    def test_blank_scalar_leaf_values_do_not_activate_the_section(self, raw: str) -> None:
        # `port` is an int, so "" and whitespace-only mean "unset".
        assert OuterOptional.load_from_dict({"APP_NESTED_PORT": raw}).nested is None

    @pytest.mark.parametrize("env_var", ["APP_BLANK_MODE", "APP_BLANK_LITERAL"])
    def test_empty_optional_enum_and_literal_leaves_do_not_activate_the_section(
        self, env_var: str
    ) -> None:
        class Mode(Enum):
            ACTIVE = "active"

        class BlankSection(DotEnvConfig):
            env_prefix = "APP_BLANK_"
            mode: Mode | None = Field(default=None)
            literal: Literal["on", "off"] | None = Field(default=None)

        class Root(DotEnvConfig):
            section: BlankSection | None = Field(default=None)

        assert Root.load_from_dict({env_var: ""}).section is None

    @pytest.mark.parametrize("env_var", ["APP_DEF_BLANK_MODE", "APP_DEF_BLANK_LITERAL"])
    def test_whitespace_defaulted_non_optional_enum_and_literal_leaves_stay_inactive(
        self, env_var: str
    ) -> None:
        class Mode(Enum):
            ACTIVE = "active"

        class DefaultedSection(DotEnvConfig):
            env_prefix = "APP_DEF_BLANK_"
            mode: Mode = Field(default=Mode.ACTIVE)
            literal: Literal["on", "off"] = Field(default="on")

        class Root(DotEnvConfig):
            section: DefaultedSection | None = Field(default=None)

        assert Root.load_from_dict({env_var: "   "}).section is None

    @pytest.mark.parametrize("env_var", ["APP_WS_OPT_MODE", "APP_WS_OPT_LITERAL"])
    def test_unmatched_whitespace_optional_enum_and_literal_leaves_activate_and_raise(
        self, env_var: str
    ) -> None:
        class Mode(Enum):
            LIVE = "live"
            BATCH = "batch"

        class OptSection(DotEnvConfig):
            env_prefix = "APP_WS_OPT_"
            mode: Mode | None = Field(default=None)
            literal: Literal["live", "batch"] | None = Field(default=None)

        class Root(DotEnvConfig):
            section: OptSection | None = Field(default=None)

        # Plain section and optional section both surface TypeCoercionError on unmatched whitespace.
        with pytest.raises(TypeCoercionError):
            OptSection.load_from_dict({env_var: "   "})

        with pytest.raises(TypeCoercionError):
            Root.load_from_dict({env_var: "   "})

    @pytest.mark.parametrize("kind", ["enum", "literal"])
    def test_unmatched_whitespace_required_enum_and_literal_leaves_activate_and_raise(
        self, kind: str
    ) -> None:
        class Mode(Enum):
            LIVE = "live"
            BATCH = "batch"

        class EnumSection(DotEnvConfig):
            env_prefix = "APP_WS_REQ_"
            value: Mode = Field()

        class LiteralSection(DotEnvConfig):
            env_prefix = "APP_WS_REQ_"
            value: Literal["live", "batch"] = Field()

        class EnumRoot(DotEnvConfig):
            section: EnumSection | None = Field(default=None)

        class LiteralRoot(DotEnvConfig):
            section: LiteralSection | None = Field(default=None)

        section_cls: type[DotEnvConfig]
        root_cls: type[DotEnvConfig]
        if kind == "enum":
            section_cls, root_cls = EnumSection, EnumRoot
        else:
            section_cls, root_cls = LiteralSection, LiteralRoot

        with pytest.raises(TypeCoercionError):
            section_cls.load_from_dict({"APP_WS_REQ_VALUE": "   "})

        with pytest.raises(TypeCoercionError):
            root_cls.load_from_dict({"APP_WS_REQ_VALUE": "   "})

    def test_a_declared_whitespace_enum_member_activates_the_section(self) -> None:
        class Mode(Enum):
            BLANK = "   "

        class Section(DotEnvConfig):
            env_prefix = "APP_MEMBER_"
            mode: Mode | None = Field(default=None)

        class Root(DotEnvConfig):
            section: Section | None = Field(default=None)

        config = Root.load_from_dict({"APP_MEMBER_MODE": "   "})

        assert config.section is not None
        assert config.section.mode is Mode.BLANK

    def test_a_disjoint_union_declared_whitespace_member_activates_the_section(self) -> None:
        class Section(DotEnvConfig):
            env_prefix = "APP_UNION_"
            value: int | Literal["   "] = Field(default=5)

        class Root(DotEnvConfig):
            section: Section | None = Field(default=None)

        config = Root.load_from_dict({"APP_UNION_VALUE": "   "})

        assert config.section is not None
        assert config.section.value == "   "

    @pytest.mark.parametrize("raw", ["", "   "], ids=["empty", "whitespace"])
    def test_an_unmatched_blank_disjoint_union_leaf_does_not_activate_the_section(
        self, raw: str
    ) -> None:
        class Section(DotEnvConfig):
            env_prefix = "APP_UNION_"
            value: int | Literal["auto"] = Field(default=5)

        class Root(DotEnvConfig):
            section: Section | None = Field(default=None)

        assert Root.load_from_dict({"APP_UNION_VALUE": raw}).section is None

    def test_an_invalid_deferred_union_is_not_hidden_by_an_inactive_section(self) -> None:
        module = types.ModuleType("tests._deferred_optional_union")
        exec(
            """
from typing import Literal

from dotenvmodel import DotEnvConfig, Field

type Worker = int | Literal[SENTINEL]


class Section(DotEnvConfig):
    env_prefix = "APP_DEFERRED_"
    worker: Worker = Field(default=7)


class Root(DotEnvConfig):
    section: Section | None = Field(default=None)


SENTINEL = 1
""",
            module.__dict__,
        )

        with pytest.raises(TypeCoercionError, match="also a valid int value"):
            module.Root.load_from_dict({})

    def test_a_whitespace_string_leaf_does_activate_the_section(self) -> None:
        config = OuterOptional.load_from_dict({"APP_NESTED_NAME": "   "})

        # `name` is a str, where whitespace is a real value.
        assert config.nested is not None
        assert config.nested.name == "   "

    def test_activates_from_the_process_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _clear_ambient_nested_env(monkeypatch)
        monkeypatch.setenv("APP_NESTED_PORT", "20")

        config = OuterOptional.load(read_dotfiles=False)

        assert config.nested is not None
        assert config.nested.port == 20

    def test_deactivates_again_when_the_environment_leaf_is_removed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_ambient_nested_env(monkeypatch)

        assert OuterOptional.load(read_dotfiles=False).nested is None

    @pytest.mark.parametrize("override", [False, True], ids=["environ-wins", "dotfile-wins"])
    def test_a_higher_precedence_empty_value_suppresses_a_dotfile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: bool
    ) -> None:
        _clear_ambient_nested_env(monkeypatch)
        dotenv_value, environ_value = ("", "55") if override else ("55", "")
        (tmp_path / ".env").write_text(f"APP_NESTED_PORT={dotenv_value}\n")
        monkeypatch.setenv("APP_NESTED_PORT", environ_value)

        config = OuterOptional.load(env_dir=tmp_path, override=override)

        # Presence, not truthiness: the empty higher-layer value wins and is unset.
        assert config.nested is None

    def test_activates_from_the_dotfile_when_the_environment_is_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_ambient_nested_env(monkeypatch)
        (tmp_path / ".env").write_text("APP_NESTED_PORT=55\n")

        config = OuterOptional.load(env_dir=tmp_path)

        assert config.nested is not None
        assert config.nested.port == 55

    def test_a_fallback_alias_activates_the_section(self) -> None:
        class AliasedSection(DotEnvConfig):
            env_prefix = "ALIASED_"
            host: str = Field(alias=["ALIASED_HOST", "LEGACY_HOST"])

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            section: AliasedSection | None = Field(default=None)

        config = Root.load_from_dict({"LEGACY_HOST": "db.internal"})

        assert config.section is not None
        assert config.section.host == "db.internal"

    def test_a_leaf_below_a_plain_section_activates_the_optional_section(self) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "OUTER_INNER_"
            value: int = Field(default=7)

        class Middle(DotEnvConfig):
            env_prefix = "OUTER_"
            inner: Inner = Field(default_factory=Inner)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            middle: Middle | None = Field(default=None)

        config = Root.load_from_dict({"OUTER_INNER_VALUE": "42"})

        assert config.middle is not None
        assert config.middle.inner.value == 42

    def test_a_leaf_below_a_nested_optional_section_activates_every_enclosing_section(
        self,
    ) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "APP_MID_INNER_"
            value: int = Field(default=7)

        class Mid(DotEnvConfig):
            env_prefix = "APP_MID_"
            inner: Inner | None = Field(default=None)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            mid: Mid | None = Field(default=None)

        config = Root.load_from_dict({"APP_MID_INNER_VALUE": "42"})

        assert config.mid is not None
        assert config.mid.inner is not None
        assert config.mid.inner.value == 42

    def test_a_bare_field_name_activates_the_section_in_a_dict_load(self) -> None:
        # `load_from_dict()` accepts a bare field name as a documented fallback.
        config = OuterOptional.load_from_dict({"port": "55"})

        assert config.nested is not None
        assert config.nested.port == 55

    def test_pep695_alias_of_an_optional_section_is_a_section(self) -> None:
        class Root(DotEnvConfig):
            env_prefix = "APP_"
            nested: MaybeNestedSection = Field(default=None)

        config = Root.load_from_dict({"APP_NESTED_PORT": "55"})

        assert config.nested is not None
        assert config.nested.port == 55

    def test_typing_optional_section_loads_and_deactivates(self) -> None:
        class Root(DotEnvConfig):
            env_prefix = "APP_"
            nested: Optional[Nested] = Field(default=None)  # noqa: UP045  # Supported spelling.

        assert Root.load_from_dict({}).nested is None

        config = Root.load_from_dict({"APP_NESTED_PORT": "55"})

        assert config.nested is not None
        assert config.nested.port == 55

    def test_a_section_in_a_multi_member_union_is_rejected_clearly(self) -> None:
        class Root(DotEnvConfig):
            env_prefix = "APP_"
            nested: Nested | int = Field(default=None)

        with pytest.raises(TypeError, match="cannot be combined with other types in a union"):
            Root.load_from_dict({"APP_NESTED_PORT": "55"})

    def test_optional_self_reference_raises_instead_of_recursing(self) -> None:
        # PEP 695's lazy alias body makes `Node -> Node | None` declarable;
        # loading it must fail loudly, exactly like a plain `Node -> Node`.
        namespace: dict[str, Any] = {"DotEnvConfig": DotEnvConfig, "Field": Field}
        exec(
            "type NodeAlias = Node | None\n"
            "class Node(DotEnvConfig):\n"
            "    env_prefix = 'N_'\n"
            "    label: str = Field(default='x')\n"
            "    child: NodeAlias = Field(default=None)\n",
            namespace,
        )

        with pytest.raises(ValueError, match="cyclic nested configuration: Node -> Node"):
            namespace["Node"].load_from_dict({"N_LABEL": "root"})


class TestOptionalNestedConfigValidation:
    """An active optional section loads and validates exactly like a plain one."""

    def test_active_section_enforces_its_required_leaves(self) -> None:
        class RequiredSection(DotEnvConfig):
            env_prefix = "APP_REQ_"
            host: str = Field()
            port: int = Field(default=1)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            section: RequiredSection | None = Field(default=None)

        # `port` activates the section; `host` then has no value.
        with pytest.raises(MissingFieldError, match="host"):
            Root.load_from_dict({"APP_REQ_PORT": "2"})

    def test_active_section_enforces_its_constraints(self) -> None:
        with pytest.raises(ConstraintViolationError):
            OuterOptional.load_from_dict({"APP_NESTED_PORT": "999"})

    def test_active_section_runs_its_post_load(self) -> None:
        class HookSection(DotEnvConfig):
            env_prefix = "APP_HOOK_"
            host: str = Field(default="localhost")

            def post_load(self) -> None:
                self.url = f"https://{self.host}"

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            section: HookSection | None = Field(default=None)

        config = Root.load_from_dict({"APP_HOOK_HOST": "db.internal"})

        assert config.section is not None
        assert config.section.url == "https://db.internal"

    def test_active_section_inherits_the_parent_policies(self) -> None:
        class PiggybackSection(DotEnvConfig):
            env_prefix = "APP_INHERIT_"
            label: str = Field(default="x")

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            strip_strings = True
            section: PiggybackSection | None = Field(default=None)

        config = Root.load_from_dict({"APP_INHERIT_LABEL": "  padded  "})

        assert config.section is not None
        assert config.section.label == "padded"

    def test_activation_uses_the_inherited_interpolation_policy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class LiteralSection(DotEnvConfig):
            env_prefix = "APP_LITERAL_"
            label: str = Field(default="fallback")

        class Root(DotEnvConfig):
            interpolate_values = False
            section: LiteralSection | None = Field(default=None)

        monkeypatch.delenv("APP_LITERAL_LABEL", raising=False)
        monkeypatch.delenv("OPTIONAL_SECTION_MISSING", raising=False)
        (tmp_path / ".env").write_text("APP_LITERAL_LABEL=${OPTIONAL_SECTION_MISSING}\n")

        config = Root.load(env_dir=tmp_path, read_environ=False, load_local=False)

        assert config.section is not None
        assert config.section.label == "${OPTIONAL_SECTION_MISSING}"

    def test_validate_false_skips_the_section_validation(self) -> None:
        config = OuterOptional.load_from_dict({"APP_NESTED_PORT": "999"}, validate=False)

        assert config.nested is not None
        assert config.nested.port == 999


class TestNestedFinitenessPolicy:
    """A nested section inherits `allow_non_finite` unless it declares its own."""

    def test_plain_section_inherits_a_strict_parent_policy(self) -> None:
        class RatioSection(DotEnvConfig):
            env_prefix = "RATIO_"
            value: float = Field(default=1.0)

        class Root(DotEnvConfig):
            allow_non_finite = False
            ratio: RatioSection = Field(default_factory=RatioSection)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Root.load_from_dict({"RATIO_VALUE": "nan"})

        assert exc_info.value.constraint == "finite"

    def test_optional_section_inherits_a_strict_parent_policy(self) -> None:
        class RatioSection(DotEnvConfig):
            env_prefix = "RATIO_"
            value: float = Field(default=1.0)

        class Root(DotEnvConfig):
            allow_non_finite = False
            ratio: RatioSection | None = Field(default=None)

        with pytest.raises(ConstraintViolationError) as exc_info:
            Root.load_from_dict({"RATIO_VALUE": "inf"})

        assert exc_info.value.constraint == "finite"

    def test_a_nested_section_can_override_the_parent_policy(self) -> None:
        class PermissiveSection(DotEnvConfig):
            env_prefix = "RATIO_"
            allow_non_finite = True
            value: float = Field(default=1.0)

        class Root(DotEnvConfig):
            allow_non_finite = False
            ratio: PermissiveSection = Field(default_factory=PermissiveSection)

        config = Root.load_from_dict({"RATIO_VALUE": "nan"})

        assert math.isnan(config.ratio.value)

    def test_a_per_field_opt_out_applies_inside_the_nested_section(self) -> None:
        class RatioSection(DotEnvConfig):
            env_prefix = "RATIO_"
            value: float = Field(default=1.0, finite=False)

        class Root(DotEnvConfig):
            allow_non_finite = False
            ratio: RatioSection = Field(default_factory=RatioSection)

        config = Root.load_from_dict({"RATIO_VALUE": "nan"})

        assert math.isnan(config.ratio.value)


class TestOptionalNestedConfigInactiveDefaults:
    """What an inactive optional section resolves to."""

    def test_required_optional_section_raises_instead_of_resolving_none(self) -> None:
        class Root(DotEnvConfig):
            env_prefix = "APP_"
            nested: Nested | None = Required

        with pytest.raises(
            MissingFieldError, match="Required field 'nested' is not set"
        ) as exc_info:
            Root.load_from_dict({})

        # The section's own env var is never read, and sibling leaves are NOT
        # fallback aliases for one another: the error names the section leaves
        # in a section-specific hint and keeps fallback_env_var_names empty.
        error = exc_info.value
        message = str(error)
        assert error.env_var_name == "APP_NESTED_PORT"
        assert error.fallback_env_var_names == ()
        assert "fallback alias" not in message.lower()
        assert "Field type: Nested | None" in message
        assert "APP_NESTED_PORT" in message
        assert "APP_NESTED_NAME" in message
        assert "APP_NESTED_ENABLED" in message

    @pytest.mark.parametrize(
        "build_marker",
        [
            pytest.param(lambda: Field(...), id="field-ellipsis"),
            pytest.param(lambda: Required, id="required-sentinel"),
            pytest.param(lambda: ..., id="bare-ellipsis"),
        ],
    )
    def test_required_optional_section_markers_behave_identically(self, build_marker: Any) -> None:
        """Field(...), Required, and bare ... keep Optional[Nested] required while Field() defaults to None."""

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            req_section: Nested | None = build_marker()
            opt_section: Nested | None = Field()

        assert Root.get_fields()["req_section"][1].required is True
        assert Root.get_fields()["opt_section"][1].required is False

        with pytest.raises(MissingFieldError, match="Required field 'req_section' is not set"):
            Root.load_from_dict({})

        loaded = Root.load_from_dict({"APP_NESTED_PORT": "25"})
        assert loaded.req_section is not None
        assert loaded.req_section.port == 25
        assert loaded.opt_section is not None

    def test_required_optional_section_with_required_leaf_gives_non_circular_hint(self) -> None:
        """Both Optional[Sec] and Sec | None render Sec and direct the operator to required leaves."""
        import typing

        class Sec(DotEnvConfig):
            port: int = Field(default=5432)
            host: str = Field()

        class PipeRoot(DotEnvConfig):
            sec: Sec | None = Field(...)

        class TypingOptionalRoot(DotEnvConfig):
            sec: typing.Optional[Sec] = Field(...)  # noqa: UP045  # Explicitly testing legacy Optional spelling.

        for root_cls in (PipeRoot, TypingOptionalRoot):
            with pytest.raises(MissingFieldError) as exc_info:
                root_cls.load_from_dict({})

            err = exc_info.value
            message = str(err)
            assert err.env_var_name == "HOST"
            assert err.fallback_env_var_names == ()
            assert "fallback alias" not in message.lower()
            assert "Field type: Sec | None" in message
            assert "Field type: Optional\n" not in message
            assert "required variable(s) (HOST)" in message
            assert "PORT, HOST" in message

            # Following the hint (setting required HOST) succeeds on the first try.
            loaded = root_cls.load_from_dict({"HOST": "db.internal"})
            assert loaded.sec is not None
            assert loaded.sec.host == "db.internal"
            assert loaded.sec.port == 5432

            # Setting only defaulted PORT activates the section and fails on HOST.
            with pytest.raises(MissingFieldError) as leaf_exc:
                root_cls.load_from_dict({"PORT": "5433"})
            assert leaf_exc.value.env_var_name == "HOST"

    def test_required_optional_section_loads_when_active(self) -> None:
        class Root(DotEnvConfig):
            env_prefix = "APP_"
            nested: Nested | None = Required

        config = Root.load_from_dict({"APP_NESTED_PORT": "20"})

        assert config.nested is not None
        assert config.nested.port == 20

    @pytest.mark.parametrize(
        "build_marker",
        [
            pytest.param(lambda: Field(...), id="field-ellipsis"),
            pytest.param(lambda: Required, id="required-sentinel"),
            pytest.param(lambda: ..., id="bare-ellipsis"),
        ],
    )
    def test_explicitly_required_optional_section_survives_forward_reference_resolution(
        self, build_marker: Any
    ) -> None:
        class Root(DotEnvConfig):
            nested: "Nested | None" = build_marker()

        with pytest.raises(MissingFieldError):
            Root.load_from_dict({})

    def test_fieldless_required_optional_section_fails_instead_of_resolving_none(self) -> None:
        class Fieldless(DotEnvConfig):
            env_prefix = "APP_FIELDLESS_"

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            section: Fieldless | None = Required

        # Nothing can ever activate a section with no leaves, so the required
        # field fails immediately rather than resolving None.
        with pytest.raises(
            MissingFieldError, match="Required field 'section' is not set"
        ) as exc_info:
            Root.load_from_dict({})
        assert "no leaf fields" in str(exc_info.value)
        assert "fallback alias" not in str(exc_info.value).lower()

    def test_default_factory_section_is_hydrated_from_its_own_defaults(self) -> None:
        class Root(DotEnvConfig):
            env_prefix = "APP_"
            nested: Nested | None = Field(default_factory=Nested)

        config = Root.load_from_dict({})

        assert isinstance(config.nested, Nested)
        assert config.nested.port == 10
        assert config.nested.name == "nested-default"

    def test_factory_hydration_populates_the_returned_instance(self) -> None:
        class Section(DotEnvConfig):
            label: str = Field(default="section-default")

        created = Section()

        class Root(DotEnvConfig):
            section: Section | None = Field(default_factory=lambda: created)

        config = Root.load_from_dict({})

        assert config.section is not None
        assert config.section is created
        assert config.section.label == "section-default"

    def test_factory_hydration_ignores_blank_values_that_left_the_section_inactive(self) -> None:
        class Section(DotEnvConfig):
            env_prefix = "APP_FACTORY_DEFAULTS_"
            label: str = Field(default="section-default")

        class Root(DotEnvConfig):
            section: Section | None = Field(default_factory=Section)

        config = Root.load_from_dict({"APP_FACTORY_DEFAULTS_LABEL": ""})

        assert config.section is not None
        assert config.section.label == "section-default"

    def test_a_declared_section_default_is_used_when_inactive(self) -> None:
        class Root(DotEnvConfig):
            env_prefix = "APP_"
            nested: Nested | None = Field(default=Nested.load_from_dict({"APP_NESTED_PORT": "42"}))

        config = Root.load_from_dict({})

        assert config.nested is not None
        assert config.nested.port == 42

    def test_a_loaded_all_none_factory_result_is_not_replaced(self) -> None:
        class Section(DotEnvConfig):
            value: str | None = Field(default=None)

        loaded = Section.load_from_dict({})

        class Root(DotEnvConfig):
            section: Section | None = Field(default_factory=lambda: loaded)

        config = Root.load_from_dict({})

        # A factory's already-populated result is the declared default, even
        # when every legitimate field value happens to be None.
        assert config.section is loaded

    def test_a_set_leaf_wins_over_the_default_factory(self) -> None:
        class Root(DotEnvConfig):
            env_prefix = "APP_"
            nested: Nested | None = Field(default_factory=Nested)

        config = Root.load_from_dict({"APP_NESTED_PORT": "20"})

        assert config.nested is not None
        assert config.nested.port == 20


class TestRequiredNestedConfigField:
    """Pins the (new, intentional) behavior for a nested config field with
    no default_factory: field_info.required is not consulted for nested
    DotEnvConfig fields, so it always resolves via the nested class's own
    defaults rather than raising MissingFieldError. "Required" is expected
    to be expressed on the nested class's own fields instead.
    """

    def test_required_nested_field_resolves_via_nested_defaults(self) -> None:
        class OuterRequiredNested(DotEnvConfig):
            env_prefix = "APP_"
            nested: Nested = Field()  # no default_factory — required=True

        config = OuterRequiredNested.load_from_dict({})

        assert isinstance(config.nested, Nested)
        assert config.nested.port == 10


class TestNestedConfigReload:
    def test_reload_picks_up_nested_env_changes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("APP_NESTED_PORT", "20")
        config = Outer.load()
        assert config.nested.port == 20

        monkeypatch.setenv("APP_NESTED_PORT", "30")
        config.reload()
        assert config.nested.port == 30

    def test_reload_transitions_an_optional_section_between_none_and_loaded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class OptionalSection(DotEnvConfig):
            env_prefix = "APP_OPTIONAL_"
            port: int = Field(default=1)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            section: OptionalSection | None = Field(default=None)

        monkeypatch.setenv("APP_OPTIONAL_PORT", "20")
        config = Root.load(read_dotfiles=False)
        assert config.section is not None
        assert config.section.port == 20

        monkeypatch.delenv("APP_OPTIONAL_PORT")
        config.reload()
        assert config.section is None

        monkeypatch.setenv("APP_OPTIONAL_PORT", "30")
        config.reload()
        assert config.section is not None
        assert config.section.port == 30

    def test_failed_nested_reload_leaves_parent_and_nested_untouched(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("APP_NESTED_PORT", "20")
        config = Outer.load()
        nested_before = config.nested
        before = dict(vars(config))

        monkeypatch.setenv("APP_TOP", "changed")
        monkeypatch.setenv("APP_NESTED_PORT", "9999")  # exceeds le=100
        with pytest.raises(ConstraintViolationError):
            config.reload()

        assert vars(config) == before
        assert config.top == "top-default"
        assert config.nested is nested_before
        assert config.nested.port == 20


class TestNestedLoadedWith:
    """A nested section's post_load() reports the enclosing load's parameters."""

    def test_nested_hook_sees_the_root_load_parameters(self, tmp_path: Path) -> None:
        seen: dict[str, LoadParams] = {}

        class Inner(DotEnvConfig):
            env_prefix = "NESTED_PARAMS_INNER_"
            port: int = Field(default=1)

            def post_load(self) -> None:
                seen["inner"] = self.loaded_with()

        class Outer(DotEnvConfig):
            env_prefix = "NESTED_PARAMS_"
            inner: Inner = Field(default_factory=Inner)

            def post_load(self) -> None:
                seen["outer"] = self.loaded_with()

        config = Outer.load(env="prod", env_dir=tmp_path)

        assert seen["inner"] is config.loaded_with()
        assert seen["outer"] is config.loaded_with()
        assert config.inner.loaded_with() is config.loaded_with()

    def test_active_optional_section_hook_sees_the_root_load_parameters(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[LoadParams] = []

        class OptionalSection(DotEnvConfig):
            env_prefix = "NESTED_PARAMS_OPTIONAL_"
            port: int = Field(default=1)

            def post_load(self) -> None:
                seen.append(self.loaded_with())

        class Root(DotEnvConfig):
            env_prefix = "NESTED_PARAMS_OPTIONAL_ROOT_"
            section: OptionalSection | None = Field(default=None)

        monkeypatch.setenv("NESTED_PARAMS_OPTIONAL_PORT", "20")
        config = Root.load(env="staging", read_dotfiles=False)

        assert config.section is not None
        assert len(seen) == 1
        assert seen[0] is config.loaded_with()
        assert config.section.loaded_with() is config.loaded_with()

    def test_hydrated_factory_section_hook_sees_the_root_load_parameters(self) -> None:
        seen: list[LoadParams] = []

        class Section(DotEnvConfig):
            env_prefix = "NESTED_PARAMS_FACTORY_"
            label: str = Field(default="section-default")

            def post_load(self) -> None:
                seen.append(self.loaded_with())

        class Root(DotEnvConfig):
            env_prefix = "NESTED_PARAMS_FACTORY_ROOT_"
            section: Section | None = Field(default_factory=Section)

        config = Root.load(env="prod", read_dotfiles=False)

        assert config.section is not None
        assert len(seen) == 1
        assert seen[0] is config.loaded_with()
        assert config.section.loaded_with() is config.loaded_with()

    def test_dict_loaded_nested_hook_cannot_read_load_parameters(self) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "NESTED_PARAMS_DICT_"
            port: int = Field(default=1)

            def post_load(self) -> None:
                self.loaded_with()

        class Outer(DotEnvConfig):
            env_prefix = "NESTED_PARAMS_DICT_ROOT_"
            inner: Inner = Field(default_factory=Inner)

        with pytest.raises(RuntimeError, match="never loaded from the environment"):
            Outer.load_from_dict({})


class TestNestedConfigIntrospection:
    def test_dict_includes_nested_instance(self) -> None:
        config = Outer.load_from_dict({})

        as_dict = config.dict()
        assert isinstance(as_dict["nested"], Nested)
        assert as_dict["nested"].port == 10

    def test_repr_renders_nested_instance(self) -> None:
        config = Outer.load_from_dict({})

        rendered = repr(config)
        assert "Nested(" in rendered
        assert "port=10" in rendered


class TestNestedEnvVarProvenance:
    """Each section publishes its own winning env-var names; the parent omits it."""

    def test_dict_load_keeps_the_container_off_the_parent_maps(self) -> None:
        config = Outer.load_from_dict({"APP_NESTED_NAME": "from-dict", "top": "from-dict"})

        # `top` was matched by its bare Python field name, which is not an env
        # var; the section container appears on neither parent map.
        assert dict(config.field_sources) == {"top": "dict"}
        assert dict(config.field_env_vars) == {"top": None}
        assert "nested" not in config.field_env_vars
        assert dict(config.nested.field_sources) == {
            "port": "default",
            "name": "dict",
            "enabled": "default",
        }
        assert dict(config.nested.field_env_vars) == {
            "port": None,
            "name": "APP_NESTED_NAME",
            "enabled": None,
        }

    def test_active_optional_section_reports_its_own_alias(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_ambient_nested_env(monkeypatch)
        (tmp_path / ".env").write_text("APP_NESTED_PORT=37\n")

        config = OuterOptional.load(env_dir=tmp_path, load_local=False)

        assert config.nested is not None
        assert dict(config.field_sources) == {}
        assert dict(config.field_env_vars) == {}
        assert dict(config.nested.field_env_vars) == {
            "port": "APP_NESTED_PORT",
            "name": None,
            "enabled": None,
        }

    def test_inactive_optional_section_leaves_both_parent_maps_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _clear_ambient_nested_env(monkeypatch)

        config = OuterOptional.load(read_dotfiles=False)

        assert config.nested is None
        assert dict(config.field_sources) == {}
        assert dict(config.field_env_vars) == {}

    def test_section_maps_always_share_their_keys(self) -> None:
        config = Outer.load_from_dict({"APP_NESTED_PORT": "42"})

        assert set(config.field_env_vars) == set(config.field_sources)
        assert set(config.nested.field_env_vars) == set(config.nested.field_sources)

    def test_reload_replaces_a_sections_winning_alias(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class AliasedSection(DotEnvConfig):
            token: str = Field(
                default="default",
                alias=("NESTED_RELOAD_NEW_TOKEN", "NESTED_RELOAD_OLD_TOKEN"),
            )

        class Root(DotEnvConfig):
            section: AliasedSection = Field(default_factory=AliasedSection)

        monkeypatch.delenv("NESTED_RELOAD_NEW_TOKEN", raising=False)
        monkeypatch.setenv("NESTED_RELOAD_OLD_TOKEN", "from-old")
        config = Root.load(read_dotfiles=False)
        assert config.section.field_env_vars["token"] == "NESTED_RELOAD_OLD_TOKEN"

        monkeypatch.delenv("NESTED_RELOAD_OLD_TOKEN")
        monkeypatch.setenv("NESTED_RELOAD_NEW_TOKEN", "from-new")
        config.reload()

        assert config.section.token == "from-new"
        assert dict(config.section.field_env_vars) == {"token": "NESTED_RELOAD_NEW_TOKEN"}


class TestDeeplyNestedConfig:
    def test_two_levels_of_nesting_resolve_defaults(self) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "APP_MID_INNER_"
            value: int = Field(default=7)

        class Mid(DotEnvConfig):
            env_prefix = "APP_MID_"
            inner: Inner = Field(default_factory=Inner)
            label: str = Field(default="mid-default")

        class Top(DotEnvConfig):
            env_prefix = "APP_"
            mid: Mid = Field(default_factory=Mid)

        config = Top.load_from_dict({})

        assert config.mid.label == "mid-default"
        assert config.mid.inner.value == 7

    def test_two_levels_of_nesting_apply_overrides(self) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "APP_MID_INNER_"
            value: int = Field(default=7)

        class Mid(DotEnvConfig):
            env_prefix = "APP_MID_"
            inner: Inner = Field(default_factory=Inner)

        class Top(DotEnvConfig):
            env_prefix = "APP_"
            mid: Mid = Field(default_factory=Mid)

        config = Top.load_from_dict({"APP_MID_INNER_VALUE": "42"})

        assert config.mid.inner.value == 42


class DeployMode(Enum):
    """Enum reached through an alias in the assembled configs below."""

    BLUE = "blue"
    GREEN = "green"


type RestartMode = Literal["graceful", "hard"]
type WorkerCount = Literal[2, 3]
type DeployModeAlias = DeployMode
type ServiceToken = SecretStr


class CacheSection(DotEnvConfig):
    """Declares no policies, so it inherits all three from the root."""

    env_prefix = "ASSEMBLY_CACHE_"
    workers: WorkerCount = Field(default=3)
    restart: RestartMode = Field(default="graceful")
    mode: DeployModeAlias = Field(default=DeployMode.GREEN)
    token: ServiceToken = Field(min_length=8)


type CacheSectionAlias = CacheSection


class AssetsSection(DotEnvConfig):
    """Overrides strip_strings and inherits the other two policies."""

    env_prefix = "ASSEMBLY_ASSETS_"
    strip_strings = False

    label: str = Field(default="assets")
    token: ServiceToken = Field(min_length=8)
    template: str = Field(default="${BASE}/v1")


type AssetsSectionAlias = AssetsSection


class AssemblyApp(DotEnvConfig):
    """Root with every section policy non-default, hosting aliased sections."""

    env_prefix = "ASSEMBLY_"
    strip_strings = True
    url_unquote_secrets = False
    interpolate_values = False

    restart: RestartMode = Field(default="graceful")
    cache: CacheSectionAlias = Field(default_factory=CacheSection)
    assets: AssetsSectionAlias = Field(default_factory=AssetsSection)


def _write_assembly_env(
    path: Path,
    *,
    workers: str = "",
    restart: str = "  hard  ",
    cache_token: str = "a%2Fb-${BASE}-cache-token-value",
) -> None:
    path.write_text(
        f"ASSEMBLY_RESTART={restart}\n"
        f"ASSEMBLY_CACHE_WORKERS={workers}\n"
        "ASSEMBLY_CACHE_RESTART=  graceful  \n"
        'ASSEMBLY_CACHE_MODE="   "\n'
        f"ASSEMBLY_CACHE_TOKEN={cache_token}\n"
        'ASSEMBLY_ASSETS_LABEL="  padded  "\n'
        "ASSEMBLY_ASSETS_TOKEN=c%2Fd-assets-token-value\n"
        "ASSEMBLY_ASSETS_TEMPLATE=${BASE}/v1\n"
    )


class TestAssembledAliasedSections:
    """The composed behaviour loads through the real load()/reload() entry
    points against a real .env file: PEP 695 aliases on nested sections and on
    Literal/Enum/SecretStr field types, non-string Literal members, blank-value
    default fallback, and nested section policy inheritance/override.
    """

    def test_real_dotenv_load_applies_every_policy_through_aliases(
        self, tmp_path, monkeypatch
    ) -> None:
        _write_assembly_env(tmp_path / ".env")
        monkeypatch.setenv("BASE", "resolved")

        config = AssemblyApp.load(env_dir=tmp_path)

        # Root policy, applied to a Literal[str] field: padded value stripped.
        assert config.restart == "hard"
        # Inherited strip_strings: padded Literal[str] stripped in the section too.
        assert config.cache.restart == "graceful"
        # Both inherited fidelity opt-outs preserve the aliased SecretStr verbatim.
        assert config.cache.token.get_secret_value() == "a%2Fb-${BASE}-cache-token-value"
        # Overridden strip_strings: padding survives in the overriding section.
        assert config.assets.label == "  padded  "
        # ...while the other two policies are still inherited there.
        assert config.assets.token.get_secret_value() == "c%2Fd-assets-token-value"
        assert config.assets.template == "${BASE}/v1"

    @pytest.mark.parametrize("workers_raw", ["", "   "], ids=["empty", "whitespace_only"])
    def test_blank_values_fall_back_to_defaults_through_aliases(
        self, tmp_path, workers_raw
    ) -> None:
        # A blank value for the non-string Literal resolves its default, and a
        # whitespace-only value for the aliased Enum does the same.
        _write_assembly_env(tmp_path / ".env", workers=workers_raw)

        config = AssemblyApp.load(env_dir=tmp_path)

        assert config.cache.workers == 3
        assert config.cache.mode is DeployMode.GREEN

    def test_reload_reloads_composed_sections_from_the_dotfile(self, tmp_path, monkeypatch) -> None:
        _write_assembly_env(tmp_path / ".env")
        monkeypatch.setenv("BASE", "resolved")

        config = AssemblyApp.load(env_dir=tmp_path)
        assert config.cache.workers == 3

        _write_assembly_env(tmp_path / ".env", workers="2", restart="  graceful  ")
        config.reload()

        assert config.cache.workers == 2
        assert config.restart == "graceful"
        # Reload keeps every composed policy, not just the overridden one.
        assert config.assets.label == "  padded  "
        assert config.cache.token.get_secret_value() == "a%2Fb-${BASE}-cache-token-value"
        assert config.assets.template == "${BASE}/v1"

    def test_constraint_failure_masks_the_aliased_secret(self, tmp_path) -> None:
        _write_assembly_env(tmp_path / ".env", cache_token="short")

        with pytest.raises(ConstraintViolationError) as exc_info:
            AssemblyApp.load(env_dir=tmp_path)

        assert "short" not in str(exc_info.value)
        assert "**********" in str(exc_info.value)

    def test_invalid_non_string_literal_member_reports_the_allowed_values(self, tmp_path) -> None:
        _write_assembly_env(tmp_path / ".env", workers="4", restart="hard")

        with pytest.raises(TypeCoercionError, match="must be one of"):
            AssemblyApp.load(env_dir=tmp_path)


class ReleaseSection(DotEnvConfig):
    """A section whose only leaf is a bounded `datetime.date`."""

    env_prefix = "APP_RELEASE_"
    since: date = Field(default=date(2025, 1, 1), ge=date(2020, 1, 1), le=date(2030, 1, 1))


class ReleaseOuter(DotEnvConfig):
    """A root holding that date section as optional."""

    env_prefix = "APP_"
    release: ReleaseSection | None = Field(default=None)


class TestOptionalNestedTemporalLeaves:
    """An optional section's activation rule treats a `date` leaf like the
    other non-string scalars (whitespace means unset), while an active section
    enforces the leaf's temporal bounds exactly like a top-level field."""

    @pytest.mark.parametrize("raw", ["", "   ", "\t\n"], ids=["empty", "spaces", "tabs"])
    def test_a_blank_date_leaf_does_not_activate_the_section(self, raw: str) -> None:
        config = ReleaseOuter.load_from_dict({"APP_RELEASE_SINCE": raw})

        assert config.release is None

    def test_a_valid_date_leaf_activates_the_section(self) -> None:
        config = ReleaseOuter.load_from_dict({"APP_RELEASE_SINCE": "2025-06-15"})

        assert config.release is not None
        assert config.release.since == date(2025, 6, 15)

    def test_an_empty_environment_value_suppresses_the_dotfile_date(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The activation rule resolves the winning value through the same
        precedence engine as the load, so `os.environ["..."]=""` disables a
        section a `.env` file would otherwise activate."""
        (tmp_path / ".env").write_text("APP_RELEASE_SINCE=2025-06-15\n")

        assert ReleaseOuter.load(env_dir=tmp_path).release is not None

        monkeypatch.setenv("APP_RELEASE_SINCE", "")
        assert ReleaseOuter.load(env_dir=tmp_path).release is None

    @pytest.mark.parametrize(
        ("raw", "constraint"),
        [
            ("2019-12-31", "ge=2020-01-01"),
            ("2030-01-02", "le=2030-01-01"),
        ],
        ids=["below-ge", "above-le"],
    )
    def test_an_active_section_enforces_its_temporal_bounds(
        self, raw: str, constraint: str
    ) -> None:
        with pytest.raises(ConstraintViolationError) as exc_info:
            ReleaseOuter.load_from_dict({"APP_RELEASE_SINCE": raw})

        assert exc_info.value.constraint == constraint
        assert exc_info.value.env_var_name == "APP_RELEASE_SINCE"

    def test_exclusive_temporal_bounds_are_enforced_in_the_section(self) -> None:
        class Window(DotEnvConfig):
            env_prefix = "APP_WINDOW_"
            first_day: date = Field(ge=date(2025, 1, 1), gt=date(2025, 1, 1), lt=date(2025, 1, 31))

        class WindowOuter(DotEnvConfig):
            env_prefix = "APP_"
            window: Window | None = Field(default=None)

        config = WindowOuter.load_from_dict({"APP_WINDOW_FIRST_DAY": "2025-01-02"})
        assert config.window is not None
        assert config.window.first_day == date(2025, 1, 2)

        with pytest.raises(ConstraintViolationError) as exc_info:
            WindowOuter.load_from_dict({"APP_WINDOW_FIRST_DAY": "2025-01-01"})
        assert exc_info.value.constraint == "gt=2025-01-01"

        with pytest.raises(ConstraintViolationError) as exc_info:
            WindowOuter.load_from_dict({"APP_WINDOW_FIRST_DAY": "2025-01-31"})
        assert exc_info.value.constraint == "lt=2025-01-31"


class TierSection(DotEnvConfig):
    """A section whose leaves read multi-alias, case-insensitive names."""

    env_prefix = "APP_TIER_"
    tier: Literal["Dev", "Prod"] = Field(
        default="dev",
        alias=["APP_TIER_NEW", "APP_TIER_OLD"],
        case_sensitive=False,
    )


class TierOuter(DotEnvConfig):
    """A root holding that section as optional."""

    env_prefix = "APP_"
    service: TierSection | None = Field(default=None)


class TestOptionalNestedCaseInsensitiveAliases:
    """A fallback alias holding differently-cased text activates an optional
    section and the value is canonicalized to the declared spelling, with
    coercion errors attributed to the alias that actually matched."""

    def test_a_differently_cased_fallback_alias_activates_and_canonicalizes(self) -> None:
        config = TierOuter.load_from_dict({"APP_TIER_OLD": "prod"})

        assert config.service is not None
        assert config.service.tier == "Prod"

    def test_a_blank_primary_alias_suppresses_a_fallback_in_the_other_layer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Layer precedence and presence-based suppression also govern activation."""
        (tmp_path / ".env").write_text("APP_TIER_OLD=prod\n")
        monkeypatch.setenv("APP_TIER_NEW", "")

        config = TierOuter.load(env_dir=tmp_path)

        assert config.service is None

    def test_a_choices_leaf_canonicalizes_through_a_fallback_alias(self) -> None:
        class ChoicesSection(DotEnvConfig):
            env_prefix = "APP_CHOICES_"
            tier: str = Field(
                default="dev",
                alias=["APP_CHOICES_NEW", "APP_CHOICES_OLD"],
                choices=["Dev", "Prod"],
                case_sensitive=False,
            )

        class ChoicesOuter(DotEnvConfig):
            env_prefix = "APP_"
            service: ChoicesSection | None = Field(default=None)

        config = ChoicesOuter.load_from_dict({"APP_CHOICES_OLD": "DEV"})

        assert config.service is not None
        assert config.service.tier == "Dev"

    @pytest.mark.parametrize(
        "env_var",
        ["APP_TIER_NEW", "APP_TIER_OLD"],
        ids=["primary-alias", "fallback-alias"],
    )
    def test_a_coercion_failure_names_the_matched_alias(self, env_var: str) -> None:
        with pytest.raises(TypeCoercionError) as exc_info:
            TierOuter.load_from_dict({env_var: "staging"})

        assert exc_info.value.env_var_name == env_var
        assert "staging" in str(exc_info.value)
