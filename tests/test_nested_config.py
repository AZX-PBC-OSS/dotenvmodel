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

from enum import Enum
from pathlib import Path
from typing import Literal

import pytest

from dotenvmodel import DotEnvConfig, Field, SecretStr
from dotenvmodel.exceptions import (
    ConstraintViolationError,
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


class TestOptionalNestedConfigLimitation:
    """Pins a KNOWN, UNFIXED gap: `Optional[Nested]` / `Nested | None` does
    not take the nested-loading branch (it's a Union, not a plain `type`),
    so it falls through to Optional scalar handling and silently discards
    the nested config instead of resolving it. This behavior is identical
    before and after the nested-config-defaults fix — not a regression,
    but a documented limitation so it isn't rediscovered as a surprise.
    """

    def test_optional_nested_config_silently_resolves_to_none(self) -> None:
        class OuterOptional(DotEnvConfig):
            env_prefix = "APP_"
            nested: Nested | None = Field(default=None)

        config = OuterOptional.load_from_dict({"APP_NESTED_PORT": "55"})

        # Known limitation: the override is silently discarded rather than
        # applied — `nested` stays None even though APP_NESTED_PORT was set.
        assert config.nested is None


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
