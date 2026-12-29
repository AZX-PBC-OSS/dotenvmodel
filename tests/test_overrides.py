"""Behavioural tests for immutable `with_overrides()` copies and layered load overrides.

Covers the override contract end to end: the accepted argument forms and
field-name-only key rule, independent cloning of the instance and every nested
section, selective validation and bottom-up `post_load()` ordering, aggregated
validation errors with branch-aware hooks, exact-`str` versus already-typed
adoption (including collections, paths, secrets, and DSNs), leaf-local
provenance updates, and sensitive-value masking. Also covers
`load(overrides=...)` layering above the environment/dotfile cascade, its
pre-I/O validation, and the secret-safe `_RecordedOverrides` snapshot a layered
load keeps for `reload()`.
"""

import copy
import gc
import logging
import pickle
import typing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import Enum, StrEnum
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, Literal, cast
from uuid import UUID

import pytest

from dotenvmodel import (
    LOGGER_NAME,
    DotEnvConfig,
    Field,
    HttpUrl,
    Json,
    LoadParams,
    PostgresDsn,
    SecretStr,
    ValidatorContext,
    field_validator,
    read_env_files,
)
from dotenvmodel.exceptions import (
    ConstraintViolationError,
    MissingFieldError,
    MultipleValidationErrors,
    TypeCoercionError,
    ValidationError,
)
from tests.conftest import assert_secret_absent_from_chain


class Section(DotEnvConfig):
    env_prefix = "OVR_SECTION_"
    port: int = Field(default=10)
    host: str = Field(default="localhost")


class Root(DotEnvConfig):
    env_prefix = "OVR_"
    name: str = Field(default="root")
    section: Section = Field(default_factory=Section)


class Numbers(DotEnvConfig):
    """One field per numeric kind the strict adoption rules distinguish."""

    env_prefix = "OVR_NUMBERS_"
    integer: int = Field(default=0)
    real: float = Field(default=0.0)
    decimal: Decimal = Field(default=Decimal(0))
    flag: bool = Field(default=False)


class AliasedSection(DotEnvConfig):
    env_prefix = "OVR_ALIAS_SECTION_"
    port: int = Field(default=10)


type SectionAlias = AliasedSection


class AliasedRoot(DotEnvConfig):
    env_prefix = "OVR_ALIAS_"
    section: SectionAlias = Field(default_factory=AliasedSection)


def _loaded_root() -> Root:
    return Root.load_from_dict({"OVR_NAME": "base", "OVR_SECTION_PORT": "11"})


class LayeredSection(DotEnvConfig):
    """Nested section whose siblings must stay on the environment cascade."""

    env_prefix = "LAYERED_SECTION_"
    host: str = Field(default="localhost")
    port: int = Field(default=10)
    region: str = Field(default="local")


class LayeredRoot(DotEnvConfig):
    """Root covering scalars, a sensitive plain string, a dict, and a section."""

    env_prefix = "LAYERED_"
    name: str = Field(default="root")
    debug: bool = Field(default=False)
    token: str = Field(default="default-token", sensitive=True)
    labels: dict[str, str] = Field(default_factory=dict)
    section: LayeredSection = Field(default_factory=LayeredSection)


class ConstrainedSection(DotEnvConfig):
    """Two constrained leaves, so one override call can fail on both."""

    env_prefix = "OVR_ERRORS_SECTION_"
    port: int = Field(default=8080, ge=1, le=65535)
    host: str = Field(default="localhost", min_length=3)


class OptionalPool(DotEnvConfig):
    """Optional section with two constrained leaves for activation failures."""

    env_prefix = "OVR_ERRORS_POOL_"
    size: int = Field(default=4, ge=1)
    timeout: int = Field(default=30, ge=1)


class ConstrainedRoot(DotEnvConfig):
    """A constrained leaf, a nested section, and an inactive optional section."""

    env_prefix = "OVR_ERRORS_"
    name: str = Field(default="root", min_length=3)
    section: ConstrainedSection = Field(default_factory=ConstrainedSection)
    pool: OptionalPool | None = Field(default=None)


_lifecycle_calls: list[str] = []


class LifecycleDb(DotEnvConfig):
    """Database section of the assembled lifecycle schema (one feature per leaf)."""

    env_prefix = "ASM_DB_"
    host: str = Field(default="db.internal")
    port: int = Field(default=5432, ge=1, le=65535)

    @field_validator("port", mode="before")
    def only_strings(self, value: str, ctx: ValidatorContext) -> str:
        # Raises AttributeError if an already-typed value ever reaches it.
        return value.strip()

    @field_validator("port")
    def record_after(self, value: int, ctx: ValidatorContext) -> int:
        _lifecycle_calls.append("db.port")
        return value


class LifecycleRoot(DotEnvConfig):
    """Assembled lifecycle schema, module-level so pickle contracts can run.

    Carries the pieces the cross-slice contract needs at once: an
    `env_selector_var`-chosen cascade, `strip_strings` inherited by the
    nested section, `SecretStr`, `PostgresDsn`, a parameterized sensitive
    collection, `mode="before"` / `mode="after"` hooks, and a `post_load()`
    that inspects `field_sources` / `fields_set`.
    """

    env_prefix = "ASM_"
    env_selector_var = "ASM_ENV"
    strip_strings = True
    app_name: str = Field(default="service")
    api_token: SecretStr = Field(default=SecretStr("default-api-token"))
    dsn: PostgresDsn = Field(default=PostgresDsn("postgresql://asm:default-pw@localhost:5432/app"))
    scopes: list[SecretStr] = Field(default_factory=list)
    workers: int = Field(default=1, ge=1)
    db: LifecycleDb = Field(default_factory=LifecycleDb)

    @field_validator("app_name", mode="before")
    def record_raw(self, value: str, ctx: ValidatorContext) -> str:
        _lifecycle_calls.append("app_name.before")
        return value

    @field_validator("app_name")
    def record_after(self, value: str, ctx: ValidatorContext) -> str:
        _lifecycle_calls.append("app_name.after")
        return value

    def post_load(self) -> None:
        self.post_load_sources = dict(self.field_sources)
        self.post_load_fields_set = set(self.fields_set)


class TestArgumentForms:
    def test_positional_mapping_applies_the_override(self) -> None:
        config = _loaded_root()

        copy = config.with_overrides({"name": "positional"})

        assert copy.name == "positional"
        assert copy.field_sources["name"] == "override"

    def test_keyword_updates_apply_the_override(self) -> None:
        config = _loaded_root()

        copy = config.with_overrides(name="keyword")

        assert copy.name == "keyword"
        assert copy.field_sources["name"] == "override"

    def test_positional_and_keyword_updates_combine_when_disjoint(self) -> None:
        config = _loaded_root()

        copy = config.with_overrides({"name": "positional"}, section={"port": 5433})

        assert copy.name == "positional"
        assert copy.section.port == 5433

    def test_duplicate_key_across_positional_and_keyword_raises_type_error(self) -> None:
        config = _loaded_root()

        with pytest.raises(TypeError, match="name"):
            config.with_overrides({"name": "positional"}, name="keyword")

        assert config.name == "base"

    def test_non_mapping_positional_argument_raises_type_error(self) -> None:
        config = _loaded_root()

        with pytest.raises(TypeError, match="list"):
            config.with_overrides(cast(Any, [("name", "positional")]))

    def test_fields_named_validate_and_overrides_are_reachable_positionally(self) -> None:
        class Clashing(DotEnvConfig):
            env_prefix = "OVR_CLASH_"
            validate: int = Field(default=1)
            overrides: str = Field(default="base")

        config = Clashing.load_from_dict({})

        copy = config.with_overrides({"validate": 2, "overrides": "changed"})

        assert copy.validate == 2
        assert copy.overrides == "changed"

    def test_validate_flag_does_not_collide_with_a_field_named_validate(self) -> None:
        class Clashing(DotEnvConfig):
            env_prefix = "OVR_CLASH_FLAG_"
            validate: int = Field(default=1, ge=1)

        config = Clashing.load_from_dict({})

        # The keyword binds to the method's own flag, so an out-of-range field
        # value is accepted and the field itself is untouched.
        copy = config.with_overrides({"validate": 0}, validate=False)

        assert copy.validate == 0

    def test_overrides_keyword_reaches_the_field_named_overrides(self) -> None:
        class Clashing(DotEnvConfig):
            env_prefix = "OVR_CLASH_KW_"
            overrides: str = Field(default="base")

        config = Clashing.load_from_dict({})

        copy = config.with_overrides(overrides="changed")

        assert copy.overrides == "changed"

    def test_type_aliased_nested_section_uses_the_mapping_contract(self) -> None:
        config = AliasedRoot.load_from_dict({"OVR_ALIAS_SECTION_PORT": "11"})

        copy = config.with_overrides({"section": {"port": 6000}})

        assert copy.section.port == 6000
        assert config.section.port == 11
        assert copy.section is not config.section
        assert copy.section.field_sources["port"] == "override"

    def test_no_overrides_returns_an_independent_copy(self) -> None:
        config = _loaded_root()

        copy = config.with_overrides()

        assert copy is not config
        assert copy.name == config.name
        assert dict(copy.field_sources) == dict(config.field_sources)
        assert copy.section is not config.section


class TestLoadedInstanceRequired:
    def test_bare_instance_cannot_be_overridden(self) -> None:
        with pytest.raises(RuntimeError, match="not loaded"):
            Root().with_overrides(name="x")

    def test_with_overrides_accepts_an_instance_whose_field_is_named_is_loaded(self) -> None:
        class ShadowingRoot(DotEnvConfig):
            env_prefix = "OVR_IS_LOADED_"
            is_loaded: bool = Field(default=False)  # pyright: ignore[reportIncompatibleMethodOverride]
            port: int = Field(default=1)

        loaded = ShadowingRoot.load_from_dict({"OVR_IS_LOADED_PORT": "2"})

        assert loaded.port == 2
        assert loaded.with_overrides(port=3).port == 3

    def test_with_overrides_accepts_a_section_whose_field_is_named_is_loaded(self) -> None:
        class ShadowingSection(DotEnvConfig):
            env_prefix = "OVR_IS_LOADED_SEC_"
            is_loaded: bool = Field(default=False)  # pyright: ignore[reportIncompatibleMethodOverride]
            port: int = Field(default=1)

        class ShadowingRoot(DotEnvConfig):
            env_prefix = "OVR_IS_LOADED_NEST_"
            section: ShadowingSection = Field(default_factory=ShadowingSection)

        loaded = ShadowingRoot.load_from_dict({"OVR_IS_LOADED_SEC_PORT": "5"})

        assert loaded.section.port == 5
        assert loaded.with_overrides({"section": {"port": 9}}).section.port == 9


class TestFieldNameContract:
    def test_unknown_field_name_raises_value_error(self) -> None:
        config = _loaded_root()

        with pytest.raises(ValueError, match="missing"):
            config.with_overrides({"missing": 1})

        assert config.name == "base"

    def test_dotted_path_is_rejected_with_a_nesting_hint(self) -> None:
        config = _loaded_root()

        with pytest.raises(ValueError, match="dotted path") as exc_info:
            config.with_overrides({"section.port": 1})

        assert "section" in str(exc_info.value)

    def test_environment_variable_name_is_rejected_as_an_unknown_field(self) -> None:
        config = _loaded_root()

        with pytest.raises(ValueError, match="OVR_NAME") as exc_info:
            config.with_overrides({"OVR_NAME": "x"})

        assert "name" in str(exc_info.value)

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("nested", id="str"),
            pytest.param(3, id="int"),
            pytest.param(Section(), id="section-instance"),
        ],
    )
    def test_non_mapping_nested_section_override_raises_type_error(self, value: object) -> None:
        config = _loaded_root()

        with pytest.raises(TypeError, match="section"):
            config.with_overrides(section=value)

        assert config.section.port == 11


class TestImmutability:
    def test_source_values_and_provenance_are_unchanged_after_success(self) -> None:
        config = _loaded_root()
        before_sources = dict(config.field_sources)
        before_section_sources = dict(config.section.field_sources)

        config.with_overrides({"name": "copy", "section": {"port": 5433}})

        assert config.name == "base"
        assert config.section.port == 11
        assert dict(config.field_sources) == before_sources
        assert dict(config.section.field_sources) == before_section_sources

    def test_copy_owns_every_nested_section(self) -> None:
        config = _loaded_root()

        copy = config.with_overrides(name="copy")

        assert copy.section is not config.section
        copy.section.port = 1
        copy.section.host = "changed"
        assert config.section.port == 11
        assert config.section.host == "localhost"

    def test_root_post_load_mutating_a_section_leaves_the_source_untouched(self) -> None:
        class Mutating(DotEnvConfig):
            env_prefix = "OVR_MUT_"
            apply: bool = Field(default=False)
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                if self.apply:
                    self.section.port = 999
                    self.section.host = "from-hook"

        config = Mutating.load_from_dict({"OVR_SECTION_PORT": "11"})

        copy = config.with_overrides(apply=True)

        assert config.section.port == 11
        assert config.section.host == "localhost"
        assert copy.section.port == 999
        assert copy.section.host == "from-hook"

    def test_post_load_mutating_a_field_container_leaves_the_source_untouched(self) -> None:
        class Mutating(DotEnvConfig):
            env_prefix = "OVR_MUT_CONTAINER_"
            apply: bool = Field(default=False)
            tags: list[str] = Field(default_factory=list)

            def post_load(self) -> None:
                if self.apply:
                    self.tags.append("from-copy")

        config = Mutating.load_from_dict({})

        copy = config.with_overrides(apply=True)

        assert copy.tags == ["from-copy"]
        assert config.tags == []

    def test_failed_validation_leaves_the_source_untouched(self) -> None:
        class GuardedSection(DotEnvConfig):
            env_prefix = "OVR_GUARDED_S_"
            port: int = Field(default=10, ge=1)

        class GuardedRoot(DotEnvConfig):
            env_prefix = "OVR_GUARDED_"
            name: str = Field(default="base")
            section: GuardedSection = Field(default_factory=GuardedSection)

        config = GuardedRoot.load_from_dict({"OVR_GUARDED_S_PORT": "11"})
        before_sources = dict(config.field_sources)

        with pytest.raises(ConstraintViolationError):
            config.with_overrides({"name": "copy", "section": {"port": 0}})

        assert config.name == "base"
        assert config.section.port == 11
        assert dict(config.field_sources) == before_sources

    def test_input_containers_are_copied_not_shared(self) -> None:
        class Collections(DotEnvConfig):
            env_prefix = "OVR_COPY_"
            tags: list[str] = Field(default_factory=list)
            limits: dict[str, int] = Field(default_factory=dict)

        config = Collections.load_from_dict({})
        tags = ["a"]
        limits = {"x": 1}

        copy = config.with_overrides(tags=tags, limits=limits)

        tags.append("b")
        limits["y"] = 2
        assert copy.tags == ["a"]
        assert copy.limits == {"x": 1}

    def test_failed_hook_cleans_a_clone_after_removing_its_section_attribute(self) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class ResourceSection(DotEnvConfig):
            env_prefix = "OVR_REMOVED_S_"

            def __init__(self) -> None:
                self._resource: Resource | None = None

            def __del__(self) -> None:
                resource = getattr(self, "_resource", None)
                if resource is not None:
                    resource.close()

        class ResourceRoot(DotEnvConfig):
            env_prefix = "OVR_REMOVED_"
            fail: bool = Field(default=False)
            section: ResourceSection = Field(default_factory=ResourceSection)

            def post_load(self) -> None:
                if self.fail:
                    del self.section
                    raise RuntimeError("discard this copy")

        config = ResourceRoot.load_from_dict({})
        resource = Resource()
        config.section._resource = resource

        with pytest.raises(RuntimeError, match="discard this copy"):
            config.with_overrides(fail=True)
        gc.collect()

        assert resource.closed is False

        del config
        gc.collect()
        assert resource.closed is True

    def test_successful_hook_does_not_release_resources_from_a_removed_section_clone(self) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class ResourceSection(DotEnvConfig):
            env_prefix = "OVR_SUCCESS_REMOVED_S_"

            def __init__(self) -> None:
                self._resource: Resource | None = None

            def __del__(self) -> None:
                resource = getattr(self, "_resource", None)
                if resource is not None:
                    resource.close()

        class ResourceRoot(DotEnvConfig):
            env_prefix = "OVR_SUCCESS_REMOVED_"
            remove: bool = Field(default=False)
            section: ResourceSection = Field(default_factory=ResourceSection)

            def post_load(self) -> None:
                if self.remove:
                    del self.section

        config = ResourceRoot.load_from_dict({})
        resource = Resource()
        config.section._resource = resource

        copy = config.with_overrides(remove=True)
        gc.collect()

        assert copy.section is None
        assert resource.closed is False

        del config
        gc.collect()
        assert resource.closed is True

    def test_successful_hook_preserves_a_section_referenced_by_a_custom_attribute(self) -> None:
        class Mutating(DotEnvConfig):
            env_prefix = "OVR_SUCCESS_RETAINED_"
            remove: bool = Field(default=False)
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                if self.remove:
                    self.saved_section = self.section
                    del self.section

        config = Mutating.load_from_dict({"OVR_SECTION_PORT": "11"})

        copy = config.with_overrides(remove=True)

        assert copy.saved_section.port == 11
        assert copy.saved_section.host == "localhost"
        assert config.section.port == 11

    def test_successful_hook_preserves_sections_referenced_by_a_container_attribute(self) -> None:
        class Mutating(DotEnvConfig):
            env_prefix = "OVR_SUCCESS_CONTAINER_"
            remove: bool = Field(default=False)
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                if self.remove:
                    self.saved_sections = [self.section]
                    del self.section

        config = Mutating.load_from_dict({"OVR_SECTION_PORT": "11"})

        copy = config.with_overrides(remove=True)

        assert copy.saved_sections[0].port == 11
        assert copy.saved_sections[0].host == "localhost"
        assert config.section.port == 11

    def test_successful_hook_preserves_sections_referenced_by_wrapper_objects(self) -> None:
        class SlottedWrapper:
            __slots__ = ("section",)

            def __init__(self, section: Section) -> None:
                self.section = section

        class NamespaceHolder(DotEnvConfig):
            env_prefix = "OVR_SUCCESS_NS_"
            remove: bool = Field(default=False)
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                if self.remove:
                    self.saved = SimpleNamespace(section=self.section)
                    del self.section

        class SlottedHolder(DotEnvConfig):
            env_prefix = "OVR_SUCCESS_SLOTTED_"
            remove: bool = Field(default=False)
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                if self.remove:
                    self.saved = SlottedWrapper(self.section)
                    del self.section

        ns_config = NamespaceHolder.load_from_dict({"OVR_SECTION_PORT": "11"})
        ns_copy = ns_config.with_overrides(remove=True)

        assert ns_copy.saved.section.port == 11
        assert ns_copy.saved.section.host == "localhost"
        assert ns_copy.saved.section.is_loaded is True
        assert ns_config.section.port == 11

        slotted_config = SlottedHolder.load_from_dict({"OVR_SECTION_PORT": "22"})
        slotted_copy = slotted_config.with_overrides(remove=True)

        assert slotted_copy.saved.section.port == 22
        assert slotted_copy.saved.section.host == "localhost"
        assert slotted_copy.saved.section.is_loaded is True
        assert slotted_config.section.port == 22

    def test_successful_hook_preserves_section_captured_by_closure(self) -> None:
        class ClosureHolder(DotEnvConfig):
            env_prefix = "OVR_SUCCESS_CLOSURE_"
            remove: bool = Field(default=False)
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                if self.remove:
                    captured = self.section
                    self.get_section = lambda: captured
                    del self.section

        config = ClosureHolder.load_from_dict({"OVR_SECTION_PORT": "33"})

        copy = config.with_overrides(remove=True)

        assert copy.get_section().port == 33
        assert copy.get_section().is_loaded is True
        assert config.section.port == 33

    @pytest.mark.parametrize(
        "retention",
        ["default", "keyword-default", "function-attribute"],
    )
    def test_successful_hook_preserves_a_section_referenced_by_a_function(
        self, retention: str
    ) -> None:
        class FunctionHolder(DotEnvConfig):
            env_prefix = "OVR_SUCCESS_FUNCTION_"
            remove: bool = Field(default=False)
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                if not self.remove:
                    return
                captured = self.section
                if retention == "default":

                    def retrieve_with_default(section: Section = captured) -> Section:
                        return section

                    retrieve = retrieve_with_default
                elif retention == "keyword-default":

                    def retrieve_with_keyword_default(*, section: Section = captured) -> Section:
                        return section

                    retrieve = retrieve_with_keyword_default
                else:

                    def retrieve_with_attribute() -> Section:
                        return cast(Section, retrieve_with_attribute.__dict__["section"])

                    retrieve_with_attribute.__dict__["section"] = captured
                    retrieve = retrieve_with_attribute
                self.get_section = retrieve
                del self.section

        config = FunctionHolder.load_from_dict({"OVR_SECTION_PORT": "11"})

        copy = config.with_overrides(remove=True)

        retained = copy.get_section()
        assert retained.port == 11
        assert retained.host == "localhost"
        assert retained.is_loaded is True
        assert config.section.port == 11

    def test_nested_override_rejects_deleted_or_replaced_section(self) -> None:
        class DeletedSectionRoot(DotEnvConfig):
            env_prefix = "OVR_DEL_SEC_"
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                if hasattr(self, "section") and self.section is not None:
                    del self.section

        class ReplacedSectionRoot(DotEnvConfig):
            env_prefix = "OVR_REPL_SEC_"
            replacement: str = Field(default="string")
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                if self.replacement == "none":
                    self.section = cast(Any, None)
                elif self.replacement == "secret":
                    self.section = cast(Any, SecretStr("s3cr3t-section-val"))
                elif self.replacement == "unloaded":
                    self.section = Section()
                else:
                    self.section = cast(Any, "not-a-section")

        class DeepDeletedRoot(DotEnvConfig):
            env_prefix = "OVR_DEEP_DEL_"
            outer: DeletedSectionRoot = Field(default_factory=DeletedSectionRoot)

        deleted = DeletedSectionRoot.load_from_dict({})
        with pytest.raises(ValueError, match=r"nested section 'section'.*NoneType") as del_exc:
            deleted.with_overrides({"section": {"port": 5433}})
        assert "_apply_overrides" not in str(del_exc.value)

        replaced_str = ReplacedSectionRoot.load_from_dict({})
        with pytest.raises(ValueError, match=r"nested section 'section'.*str") as str_exc:
            replaced_str.with_overrides({"section": {"port": 5433}})
        assert "not-a-section" not in str(str_exc.value)

        replaced_none = ReplacedSectionRoot.load_from_dict({"OVR_REPL_SEC_REPLACEMENT": "none"})
        with pytest.raises(ValueError, match=r"nested section 'section'.*NoneType"):
            replaced_none.with_overrides({"section": {"port": 5433}})

        replaced_secret = ReplacedSectionRoot.load_from_dict({"OVR_REPL_SEC_REPLACEMENT": "secret"})
        with pytest.raises(ValueError, match=r"nested section 'section'.*SecretStr") as sec_exc:
            replaced_secret.with_overrides({"section": {"port": 5433}})
        assert "s3cr3t-section-val" not in str(sec_exc.value)

        replaced_unloaded = ReplacedSectionRoot.load_from_dict(
            {"OVR_REPL_SEC_REPLACEMENT": "unloaded"}
        )
        with pytest.raises(ValueError, match=r"nested section 'section'.*not loaded"):
            replaced_unloaded.with_overrides({"section": {"port": 5433}})

        deep_deleted = DeepDeletedRoot.load_from_dict({})
        with pytest.raises(ValueError, match=r"nested section 'outer\.section'.*NoneType"):
            deep_deleted.with_overrides({"outer": {"section": {"port": 5433}}})

    def test_successful_hook_preserves_a_section_referenced_by_a_mapping_key(self) -> None:
        class Mutating(DotEnvConfig):
            env_prefix = "OVR_SUCCESS_MAPPING_KEY_"
            remove: bool = Field(default=False)
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                if self.remove:
                    self.section_by_identity = {self.section: "primary"}
                    del self.section

        config = Mutating.load_from_dict({"OVR_SECTION_PORT": "11"})

        copy = config.with_overrides(remove=True)

        retained = next(iter(copy.section_by_identity))
        assert retained.port == 11
        assert retained.host == "localhost"
        assert config.section.port == 11

    def test_failed_override_does_not_release_resources_borrowed_from_a_section(self) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class ResourceSection(DotEnvConfig):
            env_prefix = "OVR_CLEANUP_S_"
            port: int = Field(default=10, ge=1)

            def __init__(self) -> None:
                self._resource: Resource | None = None

            def __del__(self) -> None:
                resource = getattr(self, "_resource", None)
                if resource is not None:
                    resource.close()

        class ResourceRoot(DotEnvConfig):
            env_prefix = "OVR_CLEANUP_"
            section: ResourceSection = Field(default_factory=ResourceSection)

        config = ResourceRoot.load_from_dict({})
        resource = Resource()
        config.section._resource = resource

        with pytest.raises(ConstraintViolationError):
            config.with_overrides({"section": {"port": 0}})
        gc.collect()

        # The discarded copy cloned the section, so the clone must have dropped
        # the resource it borrowed rather than closing the caller's instance's.
        assert resource.closed is False

        del config
        gc.collect()
        assert resource.closed is True

    def test_custom_attributes_are_shared_shallowly_on_root_and_retained_sections(self) -> None:
        class CustomSection(DotEnvConfig):
            env_prefix = "OVR_CUSTOM_S_"
            port: int = Field(default=10)

            def __init__(self) -> None:
                self.extra: list[str] = []

        class CustomRoot(DotEnvConfig):
            env_prefix = "OVR_CUSTOM_"
            name: str = Field(default="base")
            section: CustomSection = Field(default_factory=CustomSection)

            def __init__(self) -> None:
                self.extra: list[str] = []

        config = CustomRoot.load_from_dict({})
        root_bag: list[str] = ["root"]
        section_bag: list[str] = ["section"]
        config.extra = root_bag
        config.section.extra = section_bag

        derived = config.with_overrides(name="copy")

        assert derived.extra is root_bag
        assert derived.section is not config.section
        assert derived.section.extra is section_bag

    def test_collecting_live_derived_copy_finalizes_shared_custom_resource(self) -> None:
        class Resource:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class ResourceSection(DotEnvConfig):
            env_prefix = "OVR_LIVE_FINAL_S_"
            port: int = Field(default=10)

            def __init__(self) -> None:
                self._resource: Resource | None = None

            def __del__(self) -> None:
                resource = getattr(self, "_resource", None)
                if resource is not None:
                    resource.close()

        class ResourceRoot(DotEnvConfig):
            env_prefix = "OVR_LIVE_FINAL_"
            name: str = Field(default="base")
            section: ResourceSection = Field(default_factory=ResourceSection)

            def __init__(self) -> None:
                self._resource: Resource | None = None

            def __del__(self) -> None:
                resource = getattr(self, "_resource", None)
                if resource is not None:
                    resource.close()

        config = ResourceRoot.load_from_dict({})
        root_resource = Resource()
        section_resource = Resource()
        config._resource = root_resource
        config.section._resource = section_resource

        derived = config.with_overrides(name="copy")
        del derived
        gc.collect()

        # Both root and retained nested section share non-schema attributes with
        # the source, so collecting the live derived copy runs their finalizers.
        assert root_resource.closed is True
        assert section_resource.closed is True

    def test_deleted_section_override_does_not_invoke_custom_getattr(self) -> None:
        getattr_calls: list[str] = []

        class DynamicRoot(DotEnvConfig):
            env_prefix = "OVR_DYN_GETATTR_"
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                if "section" in self.__dict__:
                    del self.section

            def __getattr__(self, name: str) -> Any:
                getattr_calls.append(name)
                return Section.load_from_dict({})

        config = DynamicRoot.load_from_dict({})

        with pytest.raises(ValueError, match=r"nested section 'section'.*NoneType"):
            config.with_overrides({"section": {"port": 5433}})

        assert getattr_calls == []

    def test_deleted_bare_section_override_does_not_invoke_custom_getattr(self) -> None:
        getattr_calls: list[str] = []

        class DynamicBareSectionRoot(DotEnvConfig):
            env_prefix = "OVR_DYN_BARE_SEC_"
            section: Section

            def post_load(self) -> None:
                if "section" in self.__dict__:
                    del self.section

            def __getattr__(self, name: str) -> Any:
                getattr_calls.append(name)
                return Section.load_from_dict({})

        config = DynamicBareSectionRoot.load_from_dict({})

        with pytest.raises(ValueError, match=r"nested section 'section'.*NoneType"):
            config.with_overrides({"section": {"port": 5433}})

        assert getattr_calls == []

    def test_deleted_bare_leaf_override_does_not_invoke_custom_getattr(self) -> None:
        getattr_calls: list[str] = []

        class DynamicBareLeafRoot(DotEnvConfig):
            env_prefix = "OVR_DYN_BARE_LEAF_"
            name: str = Field(default="base")
            tags: list[str]

            def __getattr__(self, name: str) -> Any:
                getattr_calls.append(name)
                return ["synthetic"]

        config = DynamicBareLeafRoot.load_from_dict({"OVR_DYN_BARE_LEAF_TAGS": "a,b"})
        del config.tags

        derived = config.with_overrides(name="copy")

        assert derived.name == "copy"
        assert "tags" not in derived.__dict__
        assert getattr_calls == []

    def test_deleted_bare_leaf_stays_absent_while_optional_none_remains_none(self) -> None:
        class BareAndOptionalRoot(DotEnvConfig):
            env_prefix = "OVR_BARE_OPT_LEAF_"
            name: str = Field(default="base")
            tags: list[str]
            optional_note: str | None = Field(default=None)
            items: list[str] = Field(default_factory=lambda: ["keep"])

        config = BareAndOptionalRoot.load_from_dict({"OVR_BARE_OPT_LEAF_TAGS": "a,b"})
        del config.tags

        derived = config.with_overrides(name="copy")

        assert derived.name == "copy"
        assert "tags" not in derived.__dict__
        assert "optional_note" in derived.__dict__
        assert derived.optional_note is None
        assert derived.items == ["keep"]
        assert derived.items is not config.items


class TestExactStringPipeline:
    def test_overrides_do_not_read_dotfiles_or_ambient_field_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = _loaded_root()
        monkeypatch.setenv("OVR_NAME", "ambient")

        def fail_read(*args: object, **kwargs: object) -> None:
            raise AssertionError("with_overrides() must not read dotfiles")

        monkeypatch.setattr("dotenvmodel.config.read_env_files", fail_read)

        copy = config.with_overrides({"section": {"port": 5433}})

        assert copy.name == "base"
        assert copy.section.host == "localhost"
        assert copy.section.port == 5433

    def test_exact_string_is_coerced_and_records_the_override_source(self) -> None:
        config = _loaded_root()

        copy = config.with_overrides({"section": {"port": " 5433 "}})

        assert copy.section.port == 5433
        assert copy.section.field_sources["port"] == "override"

    @pytest.mark.parametrize("field_name", ["number", "tags"], ids=["scalar", "collection"])
    def test_typed_value_skips_the_string_only_before_hook(self, field_name: str) -> None:
        class Hooked(DotEnvConfig):
            env_prefix = "OVR_BEFORE_"
            number: int = Field(default=1)
            tags: list[int] = Field(default_factory=list)

            @field_validator("number", mode="before")
            @field_validator("tags", mode="before")
            def reject_non_strings(self, value: str, ctx: ValidatorContext) -> str:
                # Fails with AttributeError if a typed override reaches it.
                return value.strip()

        config = Hooked.load_from_dict({})
        typed = {"number": 7, "tags": [1, 2]}[field_name]

        copy = config.with_overrides({field_name: typed})

        assert getattr(copy, field_name) == typed
        assert copy.field_sources[field_name] == "override"

    def test_exact_string_runs_the_before_hook_even_with_validation_off(self) -> None:
        seen: list[str] = []

        class Hooked(DotEnvConfig):
            env_prefix = "OVR_BEFORE_FLAG_"
            text: str = Field(default="default")

            @field_validator("text", mode="before")
            def uppercase(self, value: str, ctx: ValidatorContext) -> str:
                seen.append(value)
                return value.upper()

        config = Hooked.load_from_dict({})

        copy = config.with_overrides({"text": "lower"}, validate=False)

        assert copy.text == "LOWER"
        assert seen == ["lower"]

    def test_hooks_are_bound_to_the_copy_not_the_source(self) -> None:
        class Hooked(DotEnvConfig):
            env_prefix = "OVR_RECEIVER_"
            text: str = Field(default="default")

            @field_validator("text", mode="before")
            def mark_instance(self, value: str, ctx: ValidatorContext) -> str:
                self.seen_binding = True
                return value

        config = Hooked.load_from_dict({})

        copy = config.with_overrides({"text": "overridden"})

        assert copy.text == "overridden"
        assert copy.seen_binding is True
        assert getattr(config, "seen_binding", None) is None

    def test_str_enum_is_typed_and_skips_the_string_only_before_hook(self) -> None:
        calls: list[str] = []

        class Mode(StrEnum):
            ACTIVE = "active"
            IDLE = "idle"

        class Hooked(DotEnvConfig):
            env_prefix = "OVR_STR_ENUM_"
            mode: Mode = Field(default=Mode.ACTIVE)

            @field_validator("mode", mode="before")
            def normalize(self, value: str, ctx: ValidatorContext) -> str:
                calls.append(value)
                return value.strip()

        config = Hooked.load_from_dict({})

        copy = config.with_overrides(mode=Mode.IDLE)

        assert copy.mode is Mode.IDLE
        assert copy.field_sources["mode"] == "override"
        assert calls == []

    def test_nested_section_inherits_the_root_strip_policy(self) -> None:
        class PaddedSection(DotEnvConfig):
            env_prefix = "OVR_PAD_S_"
            name: str = Field(default="section-default")

        class PaddedRoot(DotEnvConfig):
            env_prefix = "OVR_PAD_"
            strip_strings = True
            section: PaddedSection = Field(default_factory=PaddedSection)

        config = PaddedRoot.load_from_dict({})

        via_mapping = config.with_overrides({"section": {"name": "  padded  "}})
        directly = config.section.with_overrides({"name": "  padded  "})

        assert via_mapping.section.name == "padded"
        assert directly.name == "padded"

    def test_direct_nested_override_preserves_environment_isolated_default_resolution(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Nested(DotEnvConfig):
            env_prefix = "OVR_DEFAULT_NESTED_"
            number: int = Field(default="${OVR_DEFAULT_NUMBER:-7}")

        class Wrapper(DotEnvConfig):
            env_prefix = "OVR_DEFAULT_ROOT_"
            section: Nested = Field(default_factory=Nested)

        config = Wrapper.load(read_dotfiles=False, read_environ=False)
        monkeypatch.setenv("OVR_DEFAULT_NUMBER", "99")

        via_root = config.with_overrides({"section": {"number": ""}})
        directly = config.section.with_overrides(number="")

        assert config.section.number == 7
        assert via_root.section.number == 7
        assert directly.number == 7

    def test_nested_section_inherits_the_root_url_unquote_policy(self) -> None:
        class SecretSection(DotEnvConfig):
            env_prefix = "OVR_QUOTE_S_"
            token: SecretStr = Field(default=SecretStr("token"))

        class QuotedRoot(DotEnvConfig):
            env_prefix = "OVR_QUOTE_"
            url_unquote_secrets = False
            section: SecretSection = Field(default_factory=SecretSection)

        config = QuotedRoot.load_from_dict({})

        copy = config.with_overrides({"section": {"token": "a%2Fb"}})

        assert copy.section.token.get_secret_value() == "a%2Fb"

    def test_blank_scalar_override_falls_back_to_the_field_default(self) -> None:
        class Numbers(DotEnvConfig):
            env_prefix = "OVR_BLANK_"
            number: int = Field(default=5)

        config = Numbers.load_from_dict({})

        copy = config.with_overrides({"number": ""})

        assert copy.number == 5
        assert copy.field_sources["number"] == "default"
        assert copy.fields_set == frozenset()

    @pytest.mark.parametrize("field_name", ["choice", "mode"], ids=["literal", "enum"])
    def test_blank_declared_member_override_falls_back_to_the_default(
        self, field_name: str
    ) -> None:
        class Mode(Enum):
            ACTIVE = "active"

        class Choices(DotEnvConfig):
            env_prefix = "OVR_BLANK_MEMBERS_"
            choice: Literal["one", "two"] = Field(default="one")
            mode: Mode = Field(default=Mode.ACTIVE)

        config = Choices.load_from_dict({})

        copy = config.with_overrides({field_name: "   "})

        assert getattr(copy, field_name) == getattr(config, field_name)
        assert copy.field_sources[field_name] == "default"
        assert field_name not in copy.fields_set

    def test_blank_optional_override_resolves_to_none_as_an_override(self) -> None:
        class Numbers(DotEnvConfig):
            env_prefix = "OVR_BLANK_OPT_"
            number: int | None = Field(default=5)

        config = Numbers.load_from_dict({})

        copy = config.with_overrides({"number": ""})

        assert copy.number is None
        assert copy.field_sources["number"] == "override"
        assert copy.fields_set == frozenset({"number"})


class TestTypedAdoption:
    def test_optional_field_accepts_none_as_an_override(self) -> None:
        class Numbers(DotEnvConfig):
            env_prefix = "OVR_NONE_"
            number: int | None = Field(default=5)

        config = Numbers.load_from_dict({})

        copy = config.with_overrides(number=None)

        assert copy.number is None
        assert copy.field_sources["number"] == "override"

    def test_non_optional_field_rejects_none(self) -> None:
        class Numbers(DotEnvConfig):
            env_prefix = "OVR_NONE_REQUIRED_"
            number: int = Field(default=5)

        config = Numbers.load_from_dict({})

        with pytest.raises(TypeCoercionError, match="Optional"):
            config.with_overrides(number=None)

    @pytest.mark.parametrize(
        ("field_name", "value", "expected", "expected_type"),
        [
            pytest.param("integer", 5, 5, int, id="accepts-int"),
            pytest.param("real", 5.5, 5.5, float, id="accepts-float"),
            pytest.param("real", 5, 5.0, float, id="widens-int-to-float"),
            pytest.param("decimal", Decimal("1.5"), Decimal("1.5"), Decimal, id="accepts-decimal"),
            pytest.param("decimal", 5, Decimal("5"), Decimal, id="widens-int-to-decimal"),
            pytest.param("flag", True, True, bool, id="accepts-bool"),
        ],
    )
    def test_numeric_values_adopt_when_their_kind_matches(
        self, field_name: str, value: object, expected: object, expected_type: type
    ) -> None:
        config = Numbers.load_from_dict({})

        copy = config.with_overrides({field_name: value})

        assert getattr(copy, field_name) == expected
        assert type(getattr(copy, field_name)) is expected_type

    @pytest.mark.parametrize(
        ("field_name", "value"),
        [
            pytest.param("integer", True, id="rejects-bool-for-int"),
            pytest.param("integer", 5.0, id="rejects-float-for-int"),
            pytest.param("real", True, id="rejects-bool-for-float"),
            pytest.param("real", Decimal("1.5"), id="rejects-decimal-for-float"),
            pytest.param("decimal", True, id="rejects-bool-for-decimal"),
            pytest.param("decimal", 1.5, id="rejects-float-for-decimal"),
            pytest.param("flag", 1, id="rejects-int-for-bool"),
        ],
    )
    def test_numeric_values_of_the_wrong_kind_are_rejected(
        self, field_name: str, value: object
    ) -> None:
        config = Numbers.load_from_dict({})
        untouched = getattr(config, field_name)

        with pytest.raises(TypeCoercionError) as exc_info:
            config.with_overrides({field_name: value})

        assert "does not match" in str(exc_info.value) or "bool is not" in str(exc_info.value)
        assert getattr(config, field_name) == untouched

    def test_int_too_large_for_float_reports_a_coercion_error(self) -> None:
        config = Numbers.load_from_dict({})

        with pytest.raises(TypeCoercionError, match="cannot be represented as float"):
            config.with_overrides(real=10**400)

        assert config.real == 0.0

    def test_enum_member_instance_is_adopted_directly(self) -> None:
        class Mode(Enum):
            ACTIVE = "active"
            IDLE = "idle"

        class Modes(DotEnvConfig):
            env_prefix = "OVR_ENUM_"
            mode: Mode = Field(default=Mode.ACTIVE)

        config = Modes.load_from_dict({})

        copy = config.with_overrides(mode=Mode.IDLE)

        assert copy.mode is Mode.IDLE

        with pytest.raises(TypeCoercionError):
            config.with_overrides(mode=1)

    def test_literal_member_is_matched_by_exact_type(self) -> None:
        class Levels(DotEnvConfig):
            env_prefix = "OVR_LITERAL_"
            level: Literal[1, 2] = Field(default=1)

        config = Levels.load_from_dict({})

        assert config.with_overrides(level=2).level == 2
        with pytest.raises(TypeCoercionError, match="must be one of"):
            config.with_overrides(level=3)

    def test_typed_path_is_finalized_with_the_field_options(self) -> None:
        class Paths(DotEnvConfig):
            env_prefix = "OVR_PATH_"
            resolved: Path = Field(default=Path("."))
            raw: Path = Field(default=Path("."), resolve_path=False)

        config = Paths.load_from_dict({})
        relative = Path("some/relative/dir")

        copy = config.with_overrides(resolved=relative, raw=relative)

        assert copy.resolved == relative.resolve()
        assert copy.raw == relative

    def test_typed_path_honours_require_exists(self, tmp_path: Path) -> None:
        class Paths(DotEnvConfig):
            env_prefix = "OVR_PATH_EXISTS_"
            cert: Path = Field(default=tmp_path, require_exists=True)

        config = Paths.load_from_dict({})
        target = tmp_path / "cert.pem"
        target.touch()

        assert config.with_overrides(cert=target).cert == target
        with pytest.raises(TypeCoercionError, match="does not exist"):
            config.with_overrides(cert=tmp_path / "missing.pem")

    def test_typed_path_override_anchors_to_the_recorded_env_dir(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("OVR_ENV_DIR_PATH_LOG_DIR=var/base\n")

        class Paths(DotEnvConfig):
            env_prefix = "OVR_ENV_DIR_PATH_"
            log_dir: Path = Field(resolve_relative_to="env_dir")

        config = Paths.load(env_dir=tmp_path, read_environ=False)

        copy = config.with_overrides(log_dir=Path("var/override"))

        assert copy.log_dir == (tmp_path / "var/override").resolve()

    def test_typed_nested_collection_override_anchors_to_the_recorded_env_dir(
        self, tmp_path: Path
    ) -> None:
        class Paths(DotEnvConfig):
            env_prefix = "OVR_ENV_DIR_COLLECTION_"
            groups: dict[str, list[Path]] = Field(
                default_factory=dict, resolve_relative_to="env_dir"
            )

        config = Paths.load(env_dir=tmp_path, read_dotfiles=False, read_environ=False)
        provided = {"logs": [Path("var/override")]}

        copy = config.with_overrides(groups=provided)

        assert copy.groups == {"logs": [(tmp_path / "var/override").resolve()]}
        assert provided == {"logs": [Path("var/override")]}

    def test_dict_derived_path_override_keeps_the_working_directory_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)

        class Paths(DotEnvConfig):
            env_prefix = "OVR_DICT_PATH_"
            log_dir: Path = Field(default=Path("var/base"), resolve_relative_to="env_dir")

        config = Paths.load_from_dict({})

        copy = config.with_overrides(log_dir=Path("var/override"))

        assert copy.log_dir == (tmp_path / "var/override").resolve()

    def test_typed_path_collection_override_checks_each_element(self, tmp_path: Path) -> None:
        target = tmp_path / "present.pem"
        target.write_text("pem", encoding="utf-8")

        class Paths(DotEnvConfig):
            env_prefix = "OVR_PATH_LIST_"
            certs: list[Path] = Field(default_factory=list, require_file=True)

        config = Paths.load_from_dict({})
        provided = [target]

        copy = config.with_overrides(certs=provided)
        assert copy.certs == [target]
        assert copy.certs is not provided

        with pytest.raises(TypeCoercionError, match="is not a file"):
            config.with_overrides(certs=[tmp_path])

    def test_sensitive_path_element_override_masks_the_path(self, tmp_path: Path) -> None:
        """Root sensitivity reaches a ``Path`` element of ``tuple[Path, SecretStr]``."""
        secret_path = Path("/nonexistent/ovr-collection-secret.pem")
        seed = tmp_path / "seed.pem"
        seed.write_text("pem", encoding="utf-8")

        class Guarded(DotEnvConfig):
            env_prefix = "OVR_TUPLE_PATH_"
            pair: tuple[Path, SecretStr] = Field(
                default=(seed, SecretStr("seed")), require_file=True
            )

        config = Guarded.load_from_dict({})

        try:
            raise ValueError(f"ambient failure containing {secret_path}")
        except ValueError:
            with pytest.raises(TypeCoercionError) as exc_info:
                config.with_overrides(pair=(secret_path, SecretStr("next")))

        assert_secret_absent_from_chain(exc_info.value, str(secret_path))
        assert exc_info.value.value == "**********"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_secret_str_is_adopted_wrapped_and_unnormalized(self) -> None:
        class Secrets(DotEnvConfig):
            env_prefix = "OVR_SECRET_"
            token: SecretStr = Field(default=SecretStr("default"))

        config = Secrets.load_from_dict({})
        provided = SecretStr("  a%2Fb  ")

        copy = config.with_overrides(token=provided)

        # A typed SecretStr is not unwrapped, stripped, or URL-unquoted: the
        # caller already produced the value.
        assert copy.token is provided
        assert copy.token.get_secret_value() == "  a%2Fb  "

    def test_dsn_is_adopted_wrapped_and_not_cross_coerced(self) -> None:
        class Dsns(DotEnvConfig):
            env_prefix = "OVR_DSN_"
            url: PostgresDsn = Field(default=PostgresDsn("postgresql://localhost/db"))

        config = Dsns.load_from_dict({})
        provided = PostgresDsn("postgresql://db.internal/app")

        copy = config.with_overrides(url=provided)

        assert isinstance(copy.url, PostgresDsn)
        assert copy.url == provided
        with pytest.raises(TypeCoercionError):
            config.with_overrides(url=HttpUrl("http://example.com"))

    def test_json_field_requires_its_declared_container_shape(self) -> None:
        class Payloads(DotEnvConfig):
            env_prefix = "OVR_JSON_"
            data: Json[dict] = Field(default_factory=dict)
            items: Json[list] = Field(default_factory=list)

        config = Payloads.load_from_dict({})
        data = {"enabled": True, "nested": [1, 2]}

        copy = config.with_overrides(data=data, items=[1, 2])

        assert copy.data == data
        data["nested"].append(3)
        assert copy.data == {"enabled": True, "nested": [1, 2]}
        with pytest.raises(TypeCoercionError, match="Expected JSON object"):
            config.with_overrides(data=[1])
        with pytest.raises(TypeCoercionError, match="Expected JSON array"):
            config.with_overrides(items={"a": 1})

    def test_optional_json_with_an_unusable_payload_rejects_a_none_override(self) -> None:
        # Static checkers reject a directly cyclic alias, so build the runtime
        # declaration the same way the owning alias suite does.
        namespace: dict[str, Any] = {
            "DotEnvConfig": DotEnvConfig,
            "Field": Field,
            "Json": Json,
        }
        exec(
            "type OverrideJsonCycle = OverrideJsonCycle\n"
            "class Config(DotEnvConfig):\n"
            "    value: Json[OverrideJsonCycle] | None = Field(default=None)\n",
            namespace,
        )
        config_cls = cast(type[DotEnvConfig], namespace["Config"])

        with pytest.raises(TypeCoercionError, match="Unsupported type"):
            config_cls.load(read_dotfiles=False, overrides={"value": None})

    def test_typed_override_reports_an_unresolvable_alias_as_a_coercion_error(self) -> None:
        namespace: dict[str, Any] = {
            "DotEnvConfig": DotEnvConfig,
            "Field": Field,
        }
        exec(
            "type OverrideBrokenAlias = UndefinedOverrideTarget\n"
            "class Config(DotEnvConfig):\n"
            "    value: OverrideBrokenAlias = Field(default='fallback')\n",
            namespace,
        )
        config_cls = cast(type[DotEnvConfig], namespace["Config"])

        with pytest.raises(TypeCoercionError, match="OverrideBrokenAlias"):
            config_cls.load(read_dotfiles=False, overrides={"value": 1})

    def test_sequence_overrides_are_copied_with_their_element_types_checked(self) -> None:
        class Sequences(DotEnvConfig):
            env_prefix = "OVR_SEQ_"
            numbers: list[int] = Field(default_factory=list)
            unique: set[str] = Field(default_factory=set)
            frozen: frozenset[str] = Field(default_factory=frozenset)
            variadic: tuple[int, ...] = Field(default=())
            fixed: tuple[int, str] = Field(default=(0, ""))

        config = Sequences.load_from_dict({})
        numbers = [1, 2]

        copy = config.with_overrides(
            numbers=numbers,
            unique={"a"},
            frozen=frozenset({"b"}),
            variadic=(1, 2),
            fixed=(3, "three"),
        )

        numbers.append(3)
        assert copy.numbers == [1, 2]
        assert copy.unique == {"a"}
        assert copy.frozen == frozenset({"b"})
        assert copy.variadic == (1, 2)
        assert copy.fixed == (3, "three")

        with pytest.raises(TypeCoercionError, match="list element at index 1"):
            config.with_overrides(numbers=[1, "2"])
        with pytest.raises(TypeCoercionError, match="bool is not"):
            config.with_overrides(numbers=[1, True])
        with pytest.raises(TypeCoercionError, match="fixed-length tuple"):
            config.with_overrides(fixed=(1, 2, 3))
        with pytest.raises(TypeCoercionError, match="element at index 1"):
            config.with_overrides(fixed=(1, 2))

    def test_empty_tuple_annotation_accepts_only_an_empty_tuple(self) -> None:
        class Sequences(DotEnvConfig):
            env_prefix = "OVR_EMPTY_TUPLE_"
            empty: tuple[()] = Field(default=())
            legacy_empty: typing.Tuple[()] = Field(default=())  # noqa: UP006  # tests legacy typing.Tuple[()] runtime shape

        config = Sequences.load_from_dict({})

        assert config.with_overrides(empty=(), legacy_empty=()).empty == ()
        assert config.with_overrides(empty="", legacy_empty="").legacy_empty == ()
        with pytest.raises(TypeCoercionError, match=r"0 element.*received 1"):
            config.with_overrides(empty=("not-empty",))
        with pytest.raises(TypeCoercionError, match=r"0 element.*received 1"):
            config.with_overrides(legacy_empty=("not-empty",))
        with pytest.raises(TypeCoercionError, match=r"0 element.*received 1"):
            config.with_overrides(legacy_empty="not-empty")

    def test_unparameterized_typing_tuple_accepts_arbitrary_tuples(self) -> None:
        class Sequences(DotEnvConfig):
            env_prefix = "OVR_BARE_TUPLE_"
            values: typing.Tuple = Field(default=())  # noqa: UP006  # tests legacy bare typing.Tuple runtime shape

        config = Sequences.load_from_dict({"OVR_BARE_TUPLE_VALUES": "a,b"})
        assert config.values == ("a", "b")

        typed_copy = config.with_overrides(values=(1, "two"))
        assert typed_copy.values == (1, "two")
        assert config.with_overrides(values="x,y,z").values == ("x", "y", "z")
        assert config.with_overrides(values="").values == ()

    def test_loaded_fixed_tuple_round_trips_through_with_overrides(self) -> None:
        class FixedTuple(DotEnvConfig):
            env_prefix = "OVR_FIXED_TUPLE_"
            pair: tuple[int, str] = Field(default=(0, ""))

        config = FixedTuple.load_from_dict({"OVR_FIXED_TUPLE_PAIR": "5,6"})
        assert config.pair == (5, "6")

        copy = config.with_overrides(pair=config.pair)
        assert copy.pair == (5, "6")
        assert copy.field_sources["pair"] == "override"

        raw_copy = config.with_overrides(pair="7,seven")
        assert raw_copy.pair == (7, "seven")
        assert raw_copy.field_sources["pair"] == "override"

    def test_mapping_override_adopts_keys_and_values(self) -> None:
        class Mappings(DotEnvConfig):
            env_prefix = "OVR_MAP_"
            limits: dict[str, int] = Field(default_factory=dict)

        config = Mappings.load_from_dict({})
        limits = {"a": 1}

        copy = config.with_overrides(limits=limits)

        limits["b"] = 2
        assert copy.limits == {"a": 1}
        with pytest.raises(TypeCoercionError, match="dict value at entry 0"):
            config.with_overrides(limits={"a": "1"})

    def test_bare_containers_are_copied(self) -> None:
        class Plain(DotEnvConfig):
            env_prefix = "OVR_PLAIN_"
            items: list = Field(default_factory=list)
            mapping: dict = Field(default_factory=dict)

        config = Plain.load_from_dict({})
        items = [{"a": 1}]

        copy = config.with_overrides(items=items, mapping={"b": 2})

        items[0]["a"] = 99
        assert copy.items == [{"a": 1}]
        assert copy.mapping == {"b": 2}

    def test_secret_collection_rejects_unwrapped_plaintext(self) -> None:
        class Tokens(DotEnvConfig):
            env_prefix = "OVR_TOKENS_"
            tokens: list[SecretStr] = Field(default_factory=list)

        config = Tokens.load_from_dict({})

        copy = config.with_overrides(tokens=[SecretStr("first"), SecretStr("second")])
        assert [token.get_secret_value() for token in copy.tokens] == ["first", "second"]

        with pytest.raises(TypeCoercionError) as exc_info:
            config.with_overrides(tokens=[SecretStr("first"), "plaintext-token"])
        assert_secret_absent_from_chain(exc_info.value, "plaintext-token", "first")

    def test_unsupported_declared_type_is_rejected(self) -> None:
        class Unsupported(DotEnvConfig):
            env_prefix = "OVR_UNSUPPORTED_"
            value: complex = Field(default=complex(1, 0))

        config = Unsupported.load_from_dict({})

        with pytest.raises(TypeCoercionError, match="Unsupported type"):
            config.with_overrides(value=complex(2, 3))

    def test_typed_scalar_kinds_are_accepted_and_mismatches_rejected(self) -> None:
        class Scalars(DotEnvConfig):
            env_prefix = "OVR_SCALARS_"
            identifier: UUID = Field(default=UUID(int=0))
            started: datetime = Field(default=datetime(2024, 1, 1, tzinfo=UTC))
            day: date = Field(default=date(2024, 1, 1))
            window: timedelta = Field(default=timedelta(minutes=1))
            where: Path = Field(default=Path("/tmp"), resolve_path=False)

        config = Scalars.load_from_dict({})
        identifier = UUID("12345678-1234-5678-1234-567812345678")
        started = datetime(2025, 5, 5, tzinfo=UTC)
        day = date(2025, 5, 5)
        window = timedelta(seconds=30)

        copy = config.with_overrides(identifier=identifier, started=started, day=day, window=window)

        assert (copy.identifier, copy.started, copy.day, copy.window) == (
            identifier,
            started,
            day,
            window,
        )
        for field_name in ("identifier", "started", "day", "window", "where"):
            with pytest.raises(TypeCoercionError, match="does not match"):
                config.with_overrides({field_name: 5})

    def test_container_type_mismatches_are_rejected(self) -> None:
        class Collections(DotEnvConfig):
            env_prefix = "OVR_CONTAINER_TYPE_"
            numbers: list[int] = Field(default_factory=list)
            limits: dict[str, int] = Field(default_factory=dict)

        config = Collections.load_from_dict({})

        with pytest.raises(TypeCoercionError, match="does not match"):
            config.with_overrides({"numbers": (1, 2)})
        with pytest.raises(TypeCoercionError, match="does not match"):
            config.with_overrides({"limits": [("a", 1)]})


class TestValidationAndHooks:
    def test_built_in_constraints_apply_by_default(self) -> None:
        class Ports(DotEnvConfig):
            env_prefix = "OVR_CONSTRAINT_"
            port: int = Field(default=8000, ge=1, le=65535)

        config = Ports.load_from_dict({})

        with pytest.raises(ConstraintViolationError):
            config.with_overrides(port=99999)
        with pytest.raises(ConstraintViolationError):
            config.with_overrides({"port": "99999"})

    def test_validate_false_skips_built_in_constraints_only(self) -> None:
        calls: list[int] = []

        class Ports(DotEnvConfig):
            env_prefix = "OVR_CONSTRAINT_OFF_"
            port: int = Field(default=8000, ge=1, le=65535)

            @field_validator("port")
            def record(self, value: int, ctx: ValidatorContext) -> int:
                calls.append(value)
                return value

        config = Ports.load_from_dict({})
        calls.clear()

        copy = config.with_overrides({"port": 99999}, validate=False)

        assert copy.port == 99999
        assert calls == [99999]

    def test_reject_blank_applies_to_overrides_and_reload(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Secrets(DotEnvConfig):
            env_prefix = "OVR_REJECT_BLANK_"
            token: str = Field(min_length=16, strip=False, reject_blank=True)

        monkeypatch.setenv("OVR_REJECT_BLANK_TOKEN", "a-valid-secret-token")
        config = Secrets.load(read_dotfiles=False)

        with pytest.raises(ConstraintViolationError) as exc_info:
            config.with_overrides(token=" " * 16)
        assert exc_info.value.constraint == "reject_blank=True"

        monkeypatch.setenv("OVR_REJECT_BLANK_TOKEN", " " * 16)
        with pytest.raises(ConstraintViolationError) as exc_info:
            config.reload()
        assert exc_info.value.constraint == "reject_blank=True"
        # A failed reload leaves the previous value in place.
        assert config.token == "a-valid-secret-token"

        # `strip=False` keeps valid surrounding whitespace in the override.
        padded = config.with_overrides(token="  padded-valid-token  ")
        assert padded.token == "  padded-valid-token  "

    def test_inline_validator_and_after_hooks_run_with_validation_off(self) -> None:
        seen: list[int] = []

        class Transformed(DotEnvConfig):
            env_prefix = "OVR_HOOKS_OFF_"
            number: int = Field(default=1, validator=lambda value, ctx: value * 2)

            @field_validator("number")
            def record(self, value: int, ctx: ValidatorContext) -> int:
                seen.append(value)
                return value + 1

        config = Transformed.load_from_dict({})
        seen.clear()

        copy = config.with_overrides(number=5, validate=False)

        assert copy.number == 11
        assert seen == [10]

    def test_after_hooks_are_not_run_for_a_none_override(self) -> None:
        seen: list[object] = []

        class Clearable(DotEnvConfig):
            env_prefix = "OVR_HOOK_NONE_"
            number: int | None = Field(default=5)

            @field_validator("number")
            def record(self, value: int, ctx: ValidatorContext) -> int:
                seen.append(value)
                return value

        config = Clearable.load_from_dict({})
        seen.clear()

        copy = config.with_overrides(number=None)

        assert copy.number is None
        assert seen == []

    def test_untouched_fields_do_not_rerun_their_after_hooks(self) -> None:
        calls: list[int] = []

        class Hooked(DotEnvConfig):
            env_prefix = "OVR_UNTOUCHED_"
            number: int = Field(default=1)
            other: int = Field(default=2)

            @field_validator("number")
            def record(self, value: int, ctx: ValidatorContext) -> int:
                calls.append(value)
                return value

        config = Hooked.load_from_dict({})
        assert calls == [1]

        config.with_overrides(other=5)
        assert calls == [1]

        config.with_overrides(number=10)
        assert calls == [1, 10]

    @pytest.mark.parametrize("value", ["short", SecretStr("short")], ids=["raw", "typed"])
    def test_sensitive_constraint_failure_detaches_an_ambient_exception(
        self, value: object
    ) -> None:
        class Guarded(DotEnvConfig):
            env_prefix = "OVR_AMBIENT_CONSTRAINT_"
            token: SecretStr = Field(default=SecretStr("sufficiently-long"), min_length=12)

        config = Guarded.load_from_dict({})

        try:
            raise ValueError("ambient failure containing short")
        except ValueError:
            with pytest.raises(ConstraintViolationError) as exc_info:
                config.with_overrides(token=value)

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert_secret_absent_from_chain(exc_info.value, "short")

    def test_sensitive_path_failure_detaches_an_ambient_exception(self) -> None:
        secret_path = "/nonexistent/ovr-ambient-secret"

        class Guarded(DotEnvConfig):
            env_prefix = "OVR_AMBIENT_PATH_"
            cert: Path = Field(default=Path("/tmp"), require_exists=True, sensitive=True)

        config = Guarded.load_from_dict({})

        try:
            raise ValueError(f"ambient failure containing {secret_path}")
        except ValueError:
            with pytest.raises(TypeCoercionError) as exc_info:
                config.with_overrides(cert=Path(secret_path))

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert_secret_absent_from_chain(exc_info.value, secret_path)

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("/nonexistent/ovr-secret-location", id="raw"),
            pytest.param(Path("/nonexistent/ovr-secret-location"), id="typed"),
        ],
    )
    def test_sensitive_path_failure_masks_the_value_and_detaches_the_chain(
        self, value: object
    ) -> None:
        secret_path = "/nonexistent/ovr-secret-location"

        class Guarded(DotEnvConfig):
            env_prefix = "OVR_GUARD_"
            cert: Path = Field(default=Path("/tmp"), require_exists=True, sensitive=True)

        config = Guarded.load_from_dict({})

        with pytest.raises(TypeCoercionError) as exc_info:
            config.with_overrides(cert=value)

        assert_secret_absent_from_chain(exc_info.value, secret_path)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("/nonexistent/ovr-warning-secret", id="raw"),
            pytest.param(Path("/nonexistent/ovr-warning-secret"), id="typed"),
        ],
    )
    def test_sensitive_path_resolution_warning_masks_the_path_and_error(
        self,
        value: object,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        secret_path = "/nonexistent/ovr-warning-secret"

        class Guarded(DotEnvConfig):
            env_prefix = "OVR_WARNING_GUARD_"
            cert: Path = Field(default=Path("/tmp"), sensitive=True)

        config = Guarded.load_from_dict({})

        def fail_resolve(_self: Path) -> Path:
            raise OSError(f"could not resolve {secret_path}")

        monkeypatch.setattr(Path, "resolve", fail_resolve)
        caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

        copy = config.with_overrides(cert=value)

        assert copy.cert == Path(secret_path)
        assert secret_path not in caplog.text
        assert "**********" in caplog.text
        assert "OSError" in caplog.text

    def test_non_sensitive_path_failure_names_the_path(self) -> None:
        class Guarded(DotEnvConfig):
            env_prefix = "OVR_GUARD_PLAIN_"
            cert: Path = Field(default=Path("/tmp"), require_exists=True)

        config = Guarded.load_from_dict({})

        with pytest.raises(TypeCoercionError, match=r"missing\-cert\.pem"):
            config.with_overrides(cert=Path("/nonexistent/missing-cert.pem"))

    def test_sensitive_literal_rejection_hides_the_member_list(self) -> None:
        class Choices(DotEnvConfig):
            env_prefix = "OVR_LITERAL_SENSITIVE_"
            level: Literal[1, 2] = Field(default=1, sensitive=True)

        config = Choices.load_from_dict({})

        with pytest.raises(TypeCoercionError, match="allowed sensitive values"):
            config.with_overrides(level=3)

    @pytest.mark.parametrize("value", ["weak-token", SecretStr("weak-token")], ids=["raw", "typed"])
    def test_sensitive_hook_keeps_its_curated_message_and_masks_the_value(
        self, value: object
    ) -> None:
        class Guarded(DotEnvConfig):
            env_prefix = "OVR_SAFE_MESSAGE_"
            token: SecretStr = Field(default_factory=lambda: SecretStr("strong"))

            @field_validator("token")
            def reject_weak(self, value: SecretStr, ctx: ValidatorContext) -> SecretStr:
                if value.get_secret_value() == "weak-token":
                    raise ConstraintViolationError(
                        field_name="token",
                        value=None,
                        constraint="strength",
                        env_var_name="OVR_SAFE_MESSAGE_TOKEN",
                        error_msg="token is too weak",
                        safe_message=True,
                    )
                return value

        config = Guarded.load_from_dict({})

        with pytest.raises(ConstraintViolationError, match="token is too weak") as exc_info:
            config.with_overrides(token=value)

        assert_secret_absent_from_chain(exc_info.value, "weak-token")
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None


class TestProvenanceAndPostLoad:
    def test_overridden_fields_record_override_and_untouched_fields_keep_theirs(self) -> None:
        config = _loaded_root()

        copy = config.with_overrides({"section": {"host": "db.internal"}})

        assert dict(copy.field_sources) == {"name": "dict"}
        assert copy.field_sources["name"] == "dict"
        assert copy.section.field_sources["port"] == "dict"
        assert copy.section.field_sources["host"] == "override"

    def test_with_overrides_clears_the_winning_env_var_only_for_overridden_leaves(self) -> None:
        config = Root.load_from_dict(
            {
                "OVR_NAME": "base",
                "OVR_SECTION_PORT": "11",
                "OVR_SECTION_HOST": "db.base",
            }
        )

        copy = config.with_overrides({"section": {"port": 22}})

        assert dict(copy.field_env_vars) == {"name": "OVR_NAME"}
        assert dict(copy.section.field_env_vars) == {
            "port": None,
            "host": "OVR_SECTION_HOST",
        }
        # Overriding an alias-backed leaf clears only the copy's map; the
        # source keeps OVR_SECTION_PORT untouched, proving its dict is not mutated.
        assert dict(config.field_env_vars) == {"name": "OVR_NAME"}
        assert dict(config.section.field_env_vars) == {
            "port": "OVR_SECTION_PORT",
            "host": "OVR_SECTION_HOST",
        }
        assert set(copy.field_env_vars) == set(copy.field_sources)
        assert set(copy.section.field_env_vars) == set(copy.section.field_sources)

    def test_layered_load_override_reports_no_env_var_and_keeps_sibling_names(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LAYERED_DEBUG", "true")
        monkeypatch.setenv("LAYERED_SECTION_HOST", "db.local")

        config = LayeredRoot.load(
            read_dotfiles=False,
            overrides={"name": "overridden", "section": {"port": 5433}},
        )

        # Overridden leaves carry no env-var name; their siblings keep the
        # alias each one actually read.
        assert dict(config.field_env_vars) == {
            "name": None,
            "debug": "LAYERED_DEBUG",
            "token": None,
            "labels": None,
        }
        assert dict(config.section.field_env_vars) == {
            "host": "LAYERED_SECTION_HOST",
            "port": None,
            "region": None,
        }

    def test_copy_reports_loaded_state_and_keeps_load_parameters(self, monkeypatch) -> None:
        monkeypatch.setenv("OVR_NAME", "from-envorin")

        config = Root.load(read_dotfiles=False)
        copy = config.with_overrides(name="copy")

        assert copy.is_loaded is True
        assert copy.section.is_loaded is True
        assert copy.loaded_with() == config.loaded_with()

    def test_dict_loaded_copy_still_has_no_recorded_load_parameters(self) -> None:
        config = _loaded_root()

        copy = config.with_overrides(name="copy")

        assert copy.is_loaded is True
        with pytest.raises(RuntimeError, match="never loaded from the environment"):
            copy.loaded_with()
        with pytest.raises(RuntimeError, match="never loaded from the environment"):
            copy.section.loaded_with()

    def test_env_loaded_copy_keeps_the_load_parameters_on_root_and_sections(
        self,
    ) -> None:
        seen: list[LoadParams] = []

        class Section(DotEnvConfig):
            env_prefix = "OVR_PARAMS_SECTION_"
            value: str = Field(default="default")

            def post_load(self) -> None:
                seen.append(self.loaded_with())

        class Config(DotEnvConfig):
            env_prefix = "OVR_PARAMS_"
            name: str = Field(default="root")
            section: Section = Field(default_factory=Section)

            def post_load(self) -> None:
                seen.append(self.loaded_with())

        config = Config.load(env="prod", read_dotfiles=False)

        copy = config.with_overrides(name="copy", section={"value": "changed"})

        assert copy.loaded_with() is config.loaded_with()
        assert copy.section.loaded_with() is config.loaded_with()
        assert len(seen) == 4
        assert all(params is config.loaded_with() for params in seen)

    def test_post_load_sees_the_committed_override_provenance(self) -> None:
        class Observed(DotEnvConfig):
            env_prefix = "OVR_OBS_"
            value: str = Field(default="default")

            def post_load(self) -> None:
                self.seen = (
                    self.is_loaded,
                    dict(self.field_sources),
                    dict(self.field_env_vars),
                    set(self.fields_set),
                )

        config = Observed.load_from_dict({"OVR_OBS_VALUE": "from-dict"})

        copy = config.with_overrides(value="overridden")

        assert copy.seen == (
            True,
            {"value": "override"},
            {"value": None},
            {"value"},
        )

    def test_post_load_runs_bottom_up_on_changed_sections_only(self) -> None:
        order: list[str] = []

        class Leaf(DotEnvConfig):
            env_prefix = "OVR_LEAF_"
            value: int = Field(default=1)

            def post_load(self) -> None:
                order.append(f"leaf:{self.value}")

        class Middle(DotEnvConfig):
            env_prefix = "OVR_MIDDLE_"
            leaf: Leaf = Field(default_factory=Leaf)

            def post_load(self) -> None:
                order.append(f"middle:{self.leaf.value}")

        class Top(DotEnvConfig):
            env_prefix = "OVR_TOP_"
            middle: Middle = Field(default_factory=Middle)
            untouched: Middle = Field(default_factory=Middle)

            def post_load(self) -> None:
                order.append(f"top:{self.middle.leaf.value}")

        config = Top.load_from_dict({})
        order.clear()

        copy = config.with_overrides({"middle": {"leaf": {"value": 7}}})

        assert order == ["leaf:7", "middle:7", "top:7"]
        assert copy.untouched.leaf.value == 1
        assert config.middle.leaf.value == 1

    def test_nested_post_load_failure_surfaces_and_leaves_the_source_untouched(self) -> None:
        class Strict(DotEnvConfig):
            env_prefix = "OVR_STRICT_"
            port: int = Field(default=10)

            def post_load(self) -> list[ValidationError] | None:
                if self.port < 1:
                    return [ValidationError(field_name="port", value=self.port, error_msg="bad")]
                return None

        class Wrapper(DotEnvConfig):
            env_prefix = "OVR_WRAP_"
            strict: Strict = Field(default_factory=Strict)

        config = Wrapper.load_from_dict({"OVR_STRICT_PORT": "10"})

        with pytest.raises(ValidationError, match="bad"):
            config.with_overrides({"strict": {"port": 0}})

        assert config.strict.port == 10


class TestErrorAggregation:
    """`with_overrides()` reports every failure together, like `load()`."""

    def test_aggregates_invalid_leaves_nested_sections_and_optional_activation(
        self,
    ) -> None:
        config = ConstrainedRoot.load_from_dict({})
        before_sources = dict(config.field_sources)
        before_section_sources = dict(config.section.field_sources)
        assert config._load_overrides is None

        with pytest.raises(MultipleValidationErrors) as exc_info:
            config.with_overrides(
                {
                    "name": "x",
                    "section": {"port": 0, "host": "db.local"},
                    "pool": {"size": 0, "timeout": 0},
                }
            )

        errors = exc_info.value.errors
        assert [error.field_name for error in errors] == ["name", "port", "size", "timeout"]
        assert [error.env_var_name for error in errors] == [
            "OVR_ERRORS_NAME",
            "OVR_ERRORS_SECTION_PORT",
            "OVR_ERRORS_POOL_SIZE",
            "OVR_ERRORS_POOL_TIMEOUT",
        ]
        assert all(isinstance(error, ConstraintViolationError) for error in errors)

        # Nothing from the failed call survives on the source: values,
        # provenance, and the recorded override tree all stay as they were.
        assert config.name == "root"
        assert config.section.port == 8080
        assert config.section.host == "localhost"
        assert config.pool is None
        assert dict(config.field_sources) == before_sources
        assert dict(config.section.field_sources) == before_section_sources
        assert config._load_overrides is None

    def test_aggregate_with_a_sensitive_failure_detaches_the_whole_exception_graph(self) -> None:
        class Guarded(DotEnvConfig):
            env_prefix = "OVR_ERRORS_SENSITIVE_"
            token: SecretStr = Field(default=SecretStr("sufficiently-long"), min_length=12)
            port: int = Field(default=1, ge=1)

        config = Guarded.load_from_dict({})
        secret = "tiny"

        try:
            raise ValueError(f"ambient failure containing {secret}")
        except ValueError:
            with pytest.raises(MultipleValidationErrors) as exc_info:
                config.with_overrides({"token": secret, "port": 0})

        assert [error.field_name for error in exc_info.value.errors] == ["token", "port"]
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert all(error.__context__ is None for error in exc_info.value.errors)
        assert_secret_absent_from_chain(exc_info.value, secret)
        assert config.token.get_secret_value() == "sufficiently-long"
        assert config.port == 1

    def test_single_optional_activation_failure_joins_the_aggregate(self) -> None:
        config = ConstrainedRoot.load_from_dict({})

        with pytest.raises(MultipleValidationErrors) as exc_info:
            config.with_overrides({"name": "x", "pool": {"size": 0}})

        assert [error.field_name for error in exc_info.value.errors] == ["name", "size"]
        assert config.pool is None

    @pytest.mark.parametrize(
        ("overrides", "expected", "env_var_name"),
        [
            ({"name": "x"}, ConstraintViolationError, "OVR_ERRORS_NAME"),
            (
                {"section": {"port": "not-a-port"}},
                TypeCoercionError,
                "OVR_ERRORS_SECTION_PORT",
            ),
        ],
        ids=["constraint", "coercion"],
    )
    def test_single_failure_raises_that_error_type_directly(
        self,
        overrides: dict[str, object],
        expected: type[ValidationError],
        env_var_name: str,
    ) -> None:
        config = ConstrainedRoot.load_from_dict({})

        with pytest.raises(expected) as exc_info:
            config.with_overrides(overrides)

        assert exc_info.value.env_var_name == env_var_name

    def test_branch_with_errors_skips_its_hook_while_a_clean_sibling_still_runs(self) -> None:
        calls: list[str] = []

        class Strict(DotEnvConfig):
            env_prefix = "OVR_ERRORS_STRICT_"
            port: int = Field(default=10, ge=1)

            def post_load(self) -> None:
                calls.append(f"strict:{self.port}")

        class CrossField(DotEnvConfig):
            env_prefix = "OVR_ERRORS_CROSS_"
            low: int = Field(default=1)
            high: int = Field(default=10)

            def post_load(self) -> list[ValidationError] | None:
                calls.append(f"cross:{self.low}")
                if self.low > self.high:
                    return [
                        ValidationError(
                            field_name="low",
                            value=self.low,
                            error_msg="low exceeds high",
                        )
                    ]
                return None

        class Root(DotEnvConfig):
            env_prefix = "OVR_ERRORS_BRANCH_"
            name: str = Field(default="root")
            strict: Strict = Field(default_factory=Strict)
            cross: CrossField = Field(default_factory=CrossField)

            def post_load(self) -> None:
                calls.append("root")

        config = Root.load_from_dict({})
        calls.clear()

        with pytest.raises(MultipleValidationErrors) as exc_info:
            config.with_overrides({"strict": {"port": 0}, "cross": {"low": 5, "high": 3}})

        # The failed branch never runs its hook; the unaffected sibling does and
        # its returned error joins the aggregate. The root, having a failed
        # descendant, does not run its own hook either.
        assert calls == ["cross:5"]
        assert [error.field_name for error in exc_info.value.errors] == ["port", "low"]
        assert exc_info.value.errors[1].error_msg == "low exceeds high"
        assert config.strict.port == 10
        assert config.cross.low == 1

    def test_hook_errors_are_collected_in_branch_order(self) -> None:
        class RaisingHook(DotEnvConfig):
            env_prefix = "OVR_ERRORS_RAISING_"
            value: int = Field(default=1)

            def post_load(self) -> None:
                if self.value == 1:  # The base load must succeed.
                    return
                raise ConstraintViolationError(
                    field_name="value",
                    value=self.value,
                    constraint="custom",
                    error_msg="rejected by a raised hook",
                )

        class AggregatingHook(DotEnvConfig):
            env_prefix = "OVR_ERRORS_AGGREGATING_"
            value: int = Field(default=1)

            def post_load(self) -> None:
                if self.value == 1:  # The base load must succeed.
                    return
                raise MultipleValidationErrors(
                    [
                        ValidationError(field_name="value", value=self.value, error_msg="first"),
                        ValidationError(field_name="value", value=self.value, error_msg="second"),
                    ]
                )

        class Root(DotEnvConfig):
            env_prefix = "OVR_ERRORS_HOOKS_"
            raising: RaisingHook = Field(default_factory=RaisingHook)
            aggregating: AggregatingHook = Field(default_factory=AggregatingHook)

        config = Root.load_from_dict({})

        with pytest.raises(MultipleValidationErrors) as exc_info:
            config.with_overrides({"raising": {"value": 2}, "aggregating": {"value": 3}})

        assert [error.error_msg for error in exc_info.value.errors] == [
            "rejected by a raised hook",
            "first",
            "second",
        ]
        assert config.raising.value == 1
        assert config.aggregating.value == 1

    def test_non_validation_error_from_a_hook_propagates_past_collected_failures(self) -> None:
        class FatalHook(DotEnvConfig):
            env_prefix = "OVR_ERRORS_FATAL_"
            value: int = Field(default=1)

            def post_load(self) -> None:
                if self.value == 1:  # The base load must succeed.
                    return
                raise RuntimeError("hook crashed")

        class Strict(DotEnvConfig):
            env_prefix = "OVR_ERRORS_FATAL_STRICT_"
            port: int = Field(default=10, ge=1)

        class Root(DotEnvConfig):
            env_prefix = "OVR_ERRORS_FATAL_ROOT_"
            strict: Strict = Field(default_factory=Strict)
            fatal: FatalHook = Field(default_factory=FatalHook)

        config = Root.load_from_dict({})

        with pytest.raises(RuntimeError, match="hook crashed"):
            config.with_overrides({"strict": {"port": 0}, "fatal": {"value": 2}})

        assert config.strict.port == 10

    def test_empty_override_mapping_copies_and_runs_only_the_root_hook(self) -> None:
        calls: list[str] = []

        class HookSection(DotEnvConfig):
            env_prefix = "OVR_ERRORS_EMPTY_SECTION_"
            port: int = Field(default=10)

            def post_load(self) -> None:
                calls.append("section")

        class Root(DotEnvConfig):
            env_prefix = "OVR_ERRORS_EMPTY_"
            section: HookSection = Field(default_factory=HookSection)

            def post_load(self) -> None:
                calls.append("root")

        config = Root.load_from_dict({})
        calls.clear()

        copy = config.with_overrides({})

        assert copy is not config
        assert copy.section is not config.section
        assert copy.section.port == 10
        assert calls == ["root"]

    def test_structural_error_fails_fast_before_any_field_is_processed(self) -> None:
        calls: list[str] = []

        class Guarded(DotEnvConfig):
            env_prefix = "OVR_ERRORS_GUARDED_"
            port: int = Field(default=10)

            @field_validator("port", mode="before")
            def record_before(self, value: str, ctx: ValidatorContext) -> str:
                calls.append("before")
                return value

            def post_load(self) -> None:
                calls.append("post_load")

        class Root(DotEnvConfig):
            env_prefix = "OVR_ERRORS_GUARDED_ROOT_"
            guarded: Guarded = Field(default_factory=Guarded)

        config = Root.load_from_dict({})
        calls.clear()

        with pytest.raises(ValueError, match="unknown override field 'port'"):
            config.with_overrides({"guarded": {"port": "not-a-number"}, "port": 0})

        assert calls == []
        assert config.guarded.port == 10

    def test_structural_errors_are_rejected_before_field_values_are_copied(self) -> None:
        copies: list[str] = []

        class CopyTracked:
            def __deepcopy__(self, memo: dict[int, Any]) -> "CopyTracked":
                copies.append("copy")
                return CopyTracked()

        class Config(DotEnvConfig):
            env_prefix = "OVR_ERRORS_COPY_"
            payload: object = Field(default_factory=CopyTracked)
            section: Section = Field(default_factory=Section)

        config = Config.load_from_dict({})
        config.with_overrides({})
        assert copies == ["copy"]
        copies.clear()

        with pytest.raises(ValueError, match="unknown override field 'missing'"):
            config.with_overrides({"missing": 1})

        del config.section
        with pytest.raises(ValueError, match=r"nested section 'section'.*NoneType"):
            config.with_overrides({"section": {"port": 0}})

        assert copies == []

    def test_structural_target_error_is_not_aggregated_with_field_failures(self) -> None:
        class DeletedSectionRoot(DotEnvConfig):
            env_prefix = "OVR_ERRORS_DELETED_"
            name: str = Field(default="root")
            section: ConstrainedSection = Field(default_factory=ConstrainedSection)

            def post_load(self) -> None:
                if hasattr(self, "section") and self.section is not None:
                    del self.section

        config = DeletedSectionRoot.load_from_dict({})

        with pytest.raises(ValueError, match=r"nested section 'section'.*NoneType"):
            config.with_overrides({"name": 1, "section": {"port": 0}})

        assert config.name == "root"

    def test_deleted_optional_section_is_a_structural_target_error(self) -> None:
        class DeletedOptionalRoot(DotEnvConfig):
            env_prefix = "OVR_ERRORS_DELETED_OPTIONAL_"
            pool: OptionalPool | None = Field(default=None)

            def post_load(self) -> None:
                if "pool" in self.__dict__:
                    del self.pool

        config = DeletedOptionalRoot.load_from_dict({})

        with pytest.raises(ValueError, match=r"nested section 'pool'.*NoneType"):
            config.with_overrides({"pool": {"size": 8}})

        assert "pool" not in config.__dict__

    def test_optional_section_deleted_by_an_earlier_override_hook_fails_structurally(self) -> None:
        class MutatingRoot(DotEnvConfig):
            env_prefix = "OVR_ERRORS_MUTATING_OPTIONAL_"
            drop: bool = Field(default=False)
            pool: OptionalPool | None = Field(default=None)

            @field_validator("drop")
            def drop_the_section(self, value: bool, ctx: ValidatorContext) -> bool:
                if value:
                    del self.pool
                return value

        config = MutatingRoot.load_from_dict({})

        with pytest.raises(ValueError, match=r"nested section 'pool'.*NoneType"):
            config.with_overrides({"drop": True, "pool": {"size": 8}})

        assert config.pool is None

    def test_optional_section_replaced_by_an_earlier_override_hook_fails_structurally(
        self,
    ) -> None:
        class MutatingRoot(DotEnvConfig):
            env_prefix = "OVR_ERRORS_REPLACING_OPTIONAL_"
            drop: bool = Field(default=False)
            pool: OptionalPool | None = Field(default=None)

            @field_validator("drop")
            def replace_the_section(self, value: bool, ctx: ValidatorContext) -> bool:
                if value:
                    self.pool = None
                return value

        config = MutatingRoot.load_from_dict({"OVR_ERRORS_POOL_SIZE": "4"})
        assert config.pool is not None

        with pytest.raises(ValueError, match=r"nested section 'pool'.*NoneType"):
            config.with_overrides({"drop": True, "pool": {"size": 8}})

        assert config.pool is not None
        assert config.pool.size == 4

    def test_section_replaced_with_loaded_section_by_an_earlier_hook_fails_structurally(
        self,
    ) -> None:
        class MutatingRoot(DotEnvConfig):
            env_prefix = "OVR_ERRORS_REPLACING_LOADED_"
            replace: bool = Field(default=False)
            section: ConstrainedSection = Field(default_factory=ConstrainedSection)

            @field_validator("replace")
            def replace_the_section(self, value: bool, ctx: ValidatorContext) -> bool:
                if value:
                    self.section = config.section
                return value

        config = MutatingRoot.load_from_dict({})

        with pytest.raises(ValueError, match=r"nested section 'section'.*replaced"):
            config.with_overrides({"replace": True, "section": {"port": 9000}})

        assert config.section.port == 8080

    def test_section_deleted_by_an_earlier_override_hook_fails_structurally(self) -> None:
        class MutatingRoot(DotEnvConfig):
            env_prefix = "OVR_ERRORS_MUTATING_"
            drop: bool = Field(default=False)
            section: ConstrainedSection = Field(default_factory=ConstrainedSection)

            @field_validator("drop")
            def drop_the_section(self, value: bool, ctx: ValidatorContext) -> bool:
                if value:
                    del self.section
                return value

        config = MutatingRoot.load_from_dict({})

        with pytest.raises(ValueError, match=r"nested section 'section'.*NoneType"):
            config.with_overrides({"drop": True, "section": {"port": 0}})

        assert config.section.port == 8080

    @pytest.mark.parametrize(
        "overrides",
        [
            pytest.param(
                {"swap": True, "outer": {"inner": {"port": 3333}}},
                id="valid-sibling",
            ),
            pytest.param(
                {"swap": True, "other": 0, "outer": {"inner": {"port": 2222}}},
                id="failing-sibling",
            ),
        ],
    )
    def test_grandchild_redirected_to_live_source_by_ancestor_hook_fails_structurally(
        self, overrides: dict[str, object]
    ) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "OVR_ERRORS_REDIRECT_INNER_"
            port: int = Field(default=8080, ge=1)

        class Outer(DotEnvConfig):
            env_prefix = "OVR_ERRORS_REDIRECT_OUTER_"
            inner: Inner = Field(default_factory=Inner)

        class Root(DotEnvConfig):
            env_prefix = "OVR_ERRORS_REDIRECT_ROOT_"
            swap: bool = Field(default=False)
            other: int = Field(default=1, ge=1)
            outer: Outer = Field(default_factory=Outer)

            @field_validator("swap")
            def redirect_grandchild(self, value: bool, ctx: ValidatorContext) -> bool:
                if value:
                    self.outer.inner = live[0].outer.inner
                return value

        source = Root.load_from_dict({})
        live: list[Root] = [source]

        with pytest.raises(ValueError, match=r"nested section 'outer\.inner'.*replaced"):
            source.with_overrides(overrides)

        assert source.outer.inner.port == 8080
        assert source.outer.inner._load_overrides is None
        assert dict(source.outer.inner.field_sources) == {"port": "default"}

    def test_leaf_validator_raising_multiple_validation_errors_keeps_later_failures(
        self,
    ) -> None:
        class LeafAggregate(DotEnvConfig):
            env_prefix = "OVR_ERRORS_LEAF_MVE_"
            first: int = Field(default=1, ge=1)
            second: int = Field(default=6, ge=5)

            @field_validator("first")
            def report_several(self, value: int, ctx: ValidatorContext) -> int:
                if value == 2:
                    raise MultipleValidationErrors(
                        [
                            ValidationError(field_name="first", value=value, error_msg="one"),
                            ValidationError(field_name="first", value=value, error_msg="two"),
                        ]
                    )
                return value

        config = LeafAggregate.load_from_dict({})

        with pytest.raises(MultipleValidationErrors) as exc_info:
            config.with_overrides({"first": 2, "second": 0})

        assert [error.field_name for error in exc_info.value.errors] == [
            "first",
            "first",
            "second",
        ]
        assert config.first == 1
        assert config.second == 6

    def test_sibling_and_cousin_staged_clone_swaps_fail_structurally(self) -> None:
        class LeafSection(DotEnvConfig):
            env_prefix = "OVR_ERRORS_SWAP_LEAF_"
            port: int = Field(default=8080, ge=1)

        class OuterSection(DotEnvConfig):
            env_prefix = "OVR_ERRORS_SWAP_OUTER_"
            inner: LeafSection = Field(default_factory=LeafSection)

        class SiblingRoot(DotEnvConfig):
            env_prefix = "OVR_ERRORS_SWAP_SIBLING_"
            swap: bool = Field(default=False)
            a: LeafSection = Field(default_factory=LeafSection)
            b: LeafSection = Field(default_factory=LeafSection)

            @field_validator("swap")
            def swap_siblings(self, value: bool, ctx: ValidatorContext) -> bool:
                if value:
                    self.a = self.b
                return value

        class CousinRoot(DotEnvConfig):
            env_prefix = "OVR_ERRORS_SWAP_COUSIN_"
            swap: bool = Field(default=False)
            outer_a: OuterSection = Field(default_factory=OuterSection)
            outer_b: OuterSection = Field(default_factory=OuterSection)

            @field_validator("swap")
            def swap_cousins(self, value: bool, ctx: ValidatorContext) -> bool:
                if value:
                    self.outer_a.inner = self.outer_b.inner
                return value

        sibling_source = SiblingRoot.load_from_dict({})
        with pytest.raises(ValueError, match=r"nested section 'a'.*replaced"):
            sibling_source.with_overrides({"swap": True, "a": {"port": 9001}})
        assert sibling_source.a.port == 8080
        assert sibling_source.b.port == 8080

        cousin_source = CousinRoot.load_from_dict({})
        with pytest.raises(ValueError, match=r"nested section 'outer_a\.inner'.*replaced"):
            cousin_source.with_overrides({"swap": True, "outer_a": {"inner": {"port": 9002}}})
        assert cousin_source.outer_a.inner.port == 8080
        assert cousin_source.outer_b.inner.port == 8080

    def test_active_optional_grandchild_cleared_by_ancestor_hook_fails_structurally(self) -> None:
        class Outer(DotEnvConfig):
            env_prefix = "OVR_ERRORS_OPT_CLEAR_OUTER_"
            pool: OptionalPool | None = Field(default=None)

        class Root(DotEnvConfig):
            env_prefix = "OVR_ERRORS_OPT_CLEAR_ROOT_"
            clear: bool = Field(default=False)
            outer: Outer = Field(default_factory=Outer)

            @field_validator("clear")
            def clear_grandchild(self, value: bool, ctx: ValidatorContext) -> bool:
                if value:
                    self.outer.pool = None
                return value

        config = Root.load_from_dict({"OVR_ERRORS_POOL_SIZE": "4"})
        assert config.outer.pool is not None

        with pytest.raises(ValueError, match=r"nested section 'outer\.pool'.*NoneType"):
            config.with_overrides({"clear": True, "outer": {"pool": {"size": 8}}})

        assert config.outer.pool is not None
        assert config.outer.pool.size == 4

    @pytest.mark.parametrize("source_kind", ["staged", "fresh"])
    def test_inactive_optional_grandchild_assigned_section_by_ancestor_hook_fails_structurally(
        self, source_kind: str
    ) -> None:
        class Outer(DotEnvConfig):
            env_prefix = "OVR_ERRORS_OPT_ASSIGN_OUTER_"
            pool: OptionalPool | None = Field(default=None)

        class Root(DotEnvConfig):
            env_prefix = "OVR_ERRORS_OPT_ASSIGN_ROOT_"
            assign: bool = Field(default=False)
            other: OptionalPool = Field(default_factory=OptionalPool)
            outer: Outer = Field(default_factory=Outer)

            @field_validator("assign")
            def assign_grandchild(self, value: bool, ctx: ValidatorContext) -> bool:
                if value:
                    self.outer.pool = (
                        self.other if source_kind == "staged" else OptionalPool.load_from_dict({})
                    )
                return value

        config = Root.load_from_dict({})
        assert config.outer.pool is None

        with pytest.raises(ValueError, match=r"nested section 'outer\.pool'.*replaced"):
            config.with_overrides({"assign": True, "outer": {"pool": {"size": 8}}})

        assert config.outer.pool is None
        assert config.other.size == 4


class TestLayeredLoadOverrides:
    """`load(overrides=...)` layers above the environment/dotfile cascade."""

    @pytest.mark.parametrize("layer_policy", [False, True], ids=["env-first", "dotfiles-first"])
    def test_overrides_beat_both_cascade_layers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layer_policy: bool
    ) -> None:
        monkeypatch.setenv("LAYERED_NAME", "from-env")
        (tmp_path / ".env").write_text("LAYERED_NAME=from-file\n")

        config = LayeredRoot.load(
            env_dir=tmp_path, override=layer_policy, overrides={"name": "from-override"}
        )

        assert config.name == "from-override"
        assert config.field_sources["name"] == "override"
        assert config.fields_set == frozenset({"name"})

    def test_partial_nested_override_leaves_siblings_on_their_own_layers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LAYERED_SECTION_HOST", "env-host")
        monkeypatch.setenv("LAYERED_SECTION_PORT", "2222")
        (tmp_path / ".env").write_text("LAYERED_SECTION_REGION=eu\n")

        config = LayeredRoot.load(env_dir=tmp_path, overrides={"section": {"port": 5433}})

        assert config.section.port == 5433
        assert config.section.host == "env-host"
        assert config.section.region == "eu"
        assert dict(config.section.field_sources) == {
            "host": "environ",
            "port": "override",
            "region": "dotenv",
        }
        # Leaf-local: the section container field appears on neither map.
        assert dict(config.field_sources) == {
            "name": "default",
            "debug": "default",
            "token": "default",
            "labels": "default",
        }

    def test_exact_string_override_takes_the_raw_string_pipeline(self) -> None:
        config = LayeredRoot.load(read_dotfiles=False, overrides={"section": {"port": "5433"}})

        assert config.section.port == 5433
        assert config.section.field_sources["port"] == "override"

    def test_exact_string_override_runs_before_and_after_hooks(self) -> None:
        seen: list[str] = []

        class Hooked(DotEnvConfig):
            env_prefix = "LAYERED_HOOK_"
            text: str = Field(default="default")

            @field_validator("text", mode="before")
            def record_before(self, value: str, ctx: ValidatorContext) -> str:
                seen.append(value)
                return value.upper()

            @field_validator("text")
            def record_after(self, value: str, ctx: ValidatorContext) -> str:
                seen.append(f"after:{value}")
                return f"{value}!"

        config = Hooked.load(read_dotfiles=False, overrides={"text": "lower"})

        assert config.text == "LOWER!"
        assert seen == ["lower", "after:LOWER"]
        assert config.field_sources["text"] == "override"

    def test_typed_override_skips_before_hooks_and_runs_after_hooks(self) -> None:
        class Hooked(DotEnvConfig):
            env_prefix = "LAYERED_TYPED_"
            number: int = Field(default=1)

            @field_validator("number", mode="before")
            def reject_non_strings(self, value: str, ctx: ValidatorContext) -> str:
                # Raises AttributeError if an already-typed value reaches it.
                return value.strip()

            @field_validator("number")
            def double(self, value: int, ctx: ValidatorContext) -> int:
                return value * 2

        config = Hooked.load(read_dotfiles=False, overrides={"number": 7})

        assert config.number == 14
        assert config.field_sources["number"] == "override"

    def test_blank_override_falls_back_to_the_field_default(self) -> None:
        class Numbers(DotEnvConfig):
            env_prefix = "LAYERED_BLANK_"
            number: int = Field(default=5)

        config = Numbers.load(read_dotfiles=False, overrides={"number": ""})

        assert config.number == 5
        assert config.field_sources["number"] == "default"
        assert config.fields_set == frozenset()

    def test_blank_override_resolves_a_template_default_from_the_load_layer(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("BASE_PORT=7000\n")

        class Templated(DotEnvConfig):
            env_prefix = "LAYERED_TEMPLATE_"
            port: int = Field(default="${BASE_PORT}")

        config = Templated.load(env_dir=tmp_path, overrides={"port": ""})

        assert config.port == 7000
        assert config.field_sources["port"] == "default"

    def test_override_satisfies_a_required_field(self) -> None:
        class Required(DotEnvConfig):
            env_prefix = "LAYERED_REQUIRED_"
            host: str = Field()

        config = Required.load(read_dotfiles=False, overrides={"host": "from-override"})

        assert config.host == "from-override"
        assert config.field_sources["host"] == "override"

    def test_post_load_sees_the_override_provenance(self) -> None:
        seen: list[dict[str, str]] = []

        class Observed(DotEnvConfig):
            env_prefix = "LAYERED_OBS_"
            port: int = Field(default=1)

            def post_load(self) -> None:
                seen.append(dict(self.field_sources))

        Observed.load(read_dotfiles=False, overrides={"port": 9000})

        assert seen == [{"port": "override"}]

    def test_typed_override_still_runs_built_in_constraints(self) -> None:
        class Bounded(DotEnvConfig):
            env_prefix = "LAYERED_BOUNDED_"
            port: int = Field(default=1, ge=1, le=100)

        with pytest.raises(ConstraintViolationError):
            Bounded.load(read_dotfiles=False, overrides={"port": 500})


class TestLayeredOverrideValidation:
    """A malformed override tree fails before any dotfile is read."""

    def test_unknown_key_fails_before_reading_dotfiles(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="unknown override field 'missing'"):
            LayeredRoot.load(env_dir=tmp_path / "missing", overrides={"missing": 1})

    def test_dotted_path_fails_before_reading_dotfiles(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="dotted path"):
            LayeredRoot.load(env_dir=tmp_path / "missing", overrides={"section.port": 1})

    def test_unknown_nested_key_fails_before_reading_dotfiles(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="unknown override field 'wrong'"):
            LayeredRoot.load(env_dir=tmp_path / "missing", overrides={"section": {"wrong": 1}})

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("nested", id="str"),
            pytest.param(3, id="int"),
            pytest.param(LayeredSection(), id="section-instance"),
        ],
    )
    def test_non_mapping_section_fails_before_reading_dotfiles(
        self, tmp_path: Path, value: object
    ) -> None:
        with pytest.raises(TypeError, match="section"):
            LayeredRoot.load(env_dir=tmp_path / "missing", overrides={"section": value})

    def test_non_mapping_overrides_fails_before_reading_dotfiles(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="list"):
            LayeredRoot.load(
                env_dir=tmp_path / "missing",
                overrides=cast(Any, [("name", "positional")]),
            )

    def test_cyclic_mapping_override_raises_coercion_error_instead_of_recursion_error(
        self,
    ) -> None:
        class MapConfig(DotEnvConfig):
            env_prefix = "OVR_CYCLIC_"
            data: dict[str, str] = Field(default_factory=dict)

        cyclic_dict: dict[str, object] = {}
        cyclic_dict["self"] = cyclic_dict

        cyclic_backing: dict[str, object] = {}
        cyclic_proxy = MappingProxyType(cyclic_backing)
        cyclic_backing["self"] = [cyclic_proxy]

        base = MapConfig.load_from_dict({})
        for payload in (cyclic_dict, cyclic_proxy):
            with pytest.raises(TypeCoercionError, match="data"):
                MapConfig.load(read_dotfiles=False, overrides={"data": payload})
            with pytest.raises(TypeCoercionError, match="data"):
                base.with_overrides(data=payload)


class TestOverridesStayOffOtherEntryPoints:
    """Only `load()` and `reload()` layer overrides.

    Each call is cast to ``Any`` on purpose: the runtime signature is the subject,
    and the type checker rejects the very call the test asserts fails.
    """

    def test_load_field_with_recorded_params_does_not_replay_the_recorded_tree(
        self, tmp_path: Path
    ) -> None:
        """`LoadParams` records how to load, never the values a load adopted."""
        (tmp_path / ".env").write_text("OVR_NAME=dotfile-name\nOVR_SECTION_PORT=7000\n")
        config = Root.load(
            env_dir=tmp_path,
            read_environ=False,
            overrides={"name": "override-name", "section": {"port": 9000}},
        )
        assert config.name == "override-name"
        assert config.section.port == 9000

        params = config.loaded_with()
        layer = read_env_files(params=params)

        assert Root.load_field("name", params=params, dotenv_layer=layer) == "dotfile-name"
        assert Root.load_field("section.port", params=params, dotenv_layer=layer) == 7000
        # A field the override tree never named still resolves its own default.
        assert Root.load_field("section.host", params=params, dotenv_layer=layer) == "localhost"

        # The provenance-returning lookup resolves the same cascade, never the
        # recorded tree: `"override"` cannot appear here.
        assert Root.load_field_with_source("name", params=params, dotenv_layer=layer) == (
            "dotfile-name",
            "dotenv",
        )
        assert Root.load_field_with_source("section.port", params=params, dotenv_layer=layer) == (
            7000,
            "dotenv",
        )
        assert Root.load_field_with_source("section.host", params=params, dotenv_layer=layer) == (
            "localhost",
            "default",
        )

    def test_require_explicit_does_not_count_a_recorded_override_as_external(
        self, tmp_path: Path
    ) -> None:
        config = Root.load(
            env_dir=tmp_path,
            read_environ=False,
            overrides={"name": "override-name"},
        )
        params = config.loaded_with()
        layer = read_env_files(params=params)

        with pytest.raises(MissingFieldError):
            Root.load_field_with_source(
                "name",
                params=params,
                dotenv_layer=layer,
                require_explicit=True,
            )

    def test_load_params_does_not_accept_overrides(self, tmp_path: Path) -> None:
        load_params = cast(Any, LoadParams)

        with pytest.raises(TypeError, match="overrides"):
            load_params(
                env="dev",
                override=False,
                env_dir=tmp_path,
                read_dotfiles=True,
                load_local=True,
                read_environ=True,
                overrides={},
            )

    def test_cached_does_not_accept_overrides(self) -> None:
        cached = cast(Any, LayeredRoot.cached)

        with pytest.raises(TypeError, match="overrides"):
            cached(overrides={})

    def test_load_from_dict_does_not_accept_overrides(self) -> None:
        load_from_dict = cast(Any, LayeredRoot.load_from_dict)

        with pytest.raises(TypeError, match="overrides"):
            load_from_dict({}, overrides={})


class TestRecordedOverrides:
    """The snapshot a layered load keeps for `reload()` is value-free and copyable."""

    def test_repr_renders_field_paths_and_never_values(self) -> None:
        config = LayeredRoot.load(
            read_dotfiles=False,
            overrides={"token": "s3cr3t-token", "section": {"port": 5433}},
        )

        rendered = repr(config._load_overrides)

        assert "s3cr3t-token" not in rendered
        assert "5433" not in rendered
        assert "token" in rendered
        assert "section.port" in rendered

        with pytest.raises(TypeError, match="recorded overrides") as exc_info:
            pickle.dumps(config)
        assert_secret_absent_from_chain(exc_info.value, "s3cr3t-token")

    def test_pickle_guard_detaches_an_ambient_exception(self) -> None:
        config = LayeredRoot.load(read_dotfiles=False, overrides={"token": "s3cr3t-token"})

        try:
            raise ValueError("ambient failure containing s3cr3t-token")
        except ValueError:
            with pytest.raises(TypeError, match="recorded overrides") as exc_info:
                pickle.dumps(config)

        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert_secret_absent_from_chain(exc_info.value, "s3cr3t-token")

    def test_repr_does_not_descend_into_a_container_valued_leaf(self) -> None:
        config = LayeredRoot.load(read_dotfiles=False, overrides={"labels": {"secret-key": "1"}})

        rendered = repr(config._load_overrides)

        assert "labels" in rendered
        assert "secret-key" not in rendered

    def test_deepcopy_preserves_values_and_replays_the_record(self) -> None:
        config = LayeredRoot.load(
            read_dotfiles=False, overrides={"name": "over", "section": {"port": 5433}}
        )

        clone = copy.deepcopy(config)

        assert clone is not config
        assert clone.name == "over"
        assert clone.section.port == 5433
        clone.reload()
        assert clone.name == "over"
        assert clone.section.port == 5433

    def test_copy_records_its_own_overrides_for_reload(self) -> None:
        config = LayeredRoot.load(read_dotfiles=False)

        clone = config.with_overrides(name="derived")

        # Only the copy holds a snapshot, so it is the one that refuses pickling.
        with pytest.raises(TypeError, match="recorded overrides"):
            pickle.dumps(clone)
        assert pickle.loads(pickle.dumps(config)).name == "root"
        clone.reload()
        assert clone.name == "derived"
        assert config.name == "root"

    def test_copy_layers_nested_overrides_onto_the_recorded_load(self) -> None:
        config = LayeredRoot.load(read_dotfiles=False, overrides={"section": {"port": 5433}})

        clone = config.with_overrides({"section": {"host": "derived-host"}})

        assert clone.section.port == 5433
        assert clone.section.host == "derived-host"
        rendered = repr(clone._load_overrides)
        assert "section.port" in rendered
        assert "section.host" in rendered
        clone.reload()
        assert clone.section.port == 5433
        assert clone.section.host == "derived-host"
        assert config.section.host == "localhost"

    def test_override_free_copy_keeps_the_source_record(self) -> None:
        config = LayeredRoot.load(read_dotfiles=False, overrides={"name": "loaded"})

        clone = config.with_overrides()

        clone.reload()
        assert clone.name == "loaded"
        assert config.name == "loaded"

    def test_dict_typed_override_replaces_its_recorded_value(self) -> None:
        config = LayeredRoot.load(read_dotfiles=False, overrides={"labels": {"a": "1"}})

        clone = config.with_overrides({"labels": {"b": "2"}})

        assert clone.labels == {"b": "2"}
        clone.reload()
        assert clone.labels == {"b": "2"}

    def test_nested_empty_override_tree_does_not_block_pickling(self) -> None:
        config = LayeredRoot.load(read_dotfiles=False, overrides={"section": {}})

        restored = pickle.loads(pickle.dumps(config))

        assert restored.section.port == 10
        assert restored.section.host == "localhost"

    def test_failed_copy_override_preserves_the_source_record(self) -> None:
        class Bounded(DotEnvConfig):
            env_prefix = "LAYERED_COPY_BOUNDED_"
            port: int = Field(default=1, ge=1, le=100)

        config = Bounded.load(read_dotfiles=False, overrides={"port": 50})

        with pytest.raises(ConstraintViolationError):
            config.with_overrides(port=500)

        assert config.port == 50
        config.reload()
        assert config.port == 50
        assert config.field_sources["port"] == "override"

    def test_copy_replays_the_raw_override_rather_than_the_hook_result(self) -> None:
        class Hooked(DotEnvConfig):
            env_prefix = "LAYERED_COPY_HOOK_"
            text: str = Field(default="default")

            @field_validator("text", mode="before")
            def uppercase(self, value: str, ctx: ValidatorContext) -> str:
                return value.upper()

            @field_validator("text")
            def decorate(self, value: str, ctx: ValidatorContext) -> str:
                return f"{value}!"

        config = Hooked.load(read_dotfiles=False)
        clone = config.with_overrides(text="lower")
        assert clone.text == "LOWER!"

        clone.reload()

        assert clone.text == "LOWER!"
        assert config.text == "default!"

    def test_read_only_mappings_are_accepted_and_replayed(self) -> None:
        overrides = MappingProxyType(
            {"name": "read-only", "section": MappingProxyType({"port": 5433})}
        )

        config = LayeredRoot.load(read_dotfiles=False, overrides=overrides)

        assert config.name == "read-only"
        assert config.section.port == 5433
        config.reload()
        assert config.name == "read-only"
        assert config.section.port == 5433

    def test_secret_collection_override_is_snapshotted_without_pickling(self) -> None:
        class Secrets(DotEnvConfig):
            env_prefix = "LAYERED_SECRETS_"
            tokens: list[SecretStr] = Field(default_factory=list)

        config = Secrets.load(read_dotfiles=False, overrides={"tokens": [SecretStr("s3cr3t")]})

        # The snapshot deep-copies the list, which reaches each SecretStr's own
        # deepcopy; a pickle-based copy would trip its anti-serialization guard.
        config.reload()
        assert [token.get_secret_value() for token in config.tokens] == ["s3cr3t"]


class TestAssembledLifecycle:
    """All four slices compose on one schema, driven through one workflow."""

    @staticmethod
    def _write_cascade(tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("ASM_DB_HOST=base-host\n")
        (tmp_path / ".env.dev").write_text("ASM_DB_PORT=6500\n")
        (tmp_path / ".env.dev.local").write_text("ASM_APP_NAME=local-name\n")

    def test_full_lifecycle_layers_overrides_and_reloads(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _lifecycle_calls.clear()
        self._write_cascade(tmp_path)
        monkeypatch.setenv("ASM_ENV", "dev")
        monkeypatch.setenv("ASM_WORKERS", "3")

        # 1. `load(overrides=...)` layers above the cascade, and the recorded
        #    provenance is already committed when `post_load()` runs.
        config = LifecycleRoot.load(
            env_dir=tmp_path,
            overrides={"app_name": "  hotfix  ", "db": {"port": "6544"}},
        )

        assert config.app_name == "hotfix"
        assert config.db.port == 6544
        assert config.db.host == "base-host"
        assert config.workers == 3
        assert config.api_token.get_secret_value() == "default-api-token"
        assert dict(config.field_sources) == {
            "app_name": "override",
            "api_token": "default",
            "dsn": "default",
            "scopes": "default",
            "workers": "environ",
        }
        assert config.fields_set == frozenset({"app_name", "workers"})
        assert config.post_load_sources == dict(config.field_sources)
        assert config.post_load_fields_set == set(config.fields_set)
        assert dict(config.db.field_sources) == {"host": "dotenv", "port": "override"}
        # Exact-`str` overrides take the full raw-string pipeline.
        assert _lifecycle_calls == ["app_name.before", "app_name.after", "db.port"]

        # 2. `with_overrides()` derives an independent copy: a typed override
        #    skips the string-only `mode="before"` hook but still runs the
        #    `mode="after"` hook, and the record merges for the copy alone.
        _lifecycle_calls.clear()
        copy = config.with_overrides(
            {"db": {"port": 6600}}, scopes=[SecretStr("read"), SecretStr("write")]
        )

        assert copy.db.port == 6600
        assert copy.db.field_sources["port"] == "override"
        assert [token.get_secret_value() for token in copy.scopes] == ["read", "write"]
        assert copy.field_sources["scopes"] == "override"
        assert _lifecycle_calls == ["db.port"]
        assert config.db.port == 6544
        assert config.scopes == []

        # 3. `cached_override()` installs the derived copy as the singleton.
        with LifecycleRoot.cached_override(copy):
            assert LifecycleRoot.peek_cached() is copy
            assert LifecycleRoot.is_cached() is True
        assert LifecycleRoot.is_cached() is False

        # 4. `iter_sensitive_values()` seeds a scrubber with every secret the
        #    copy holds, including the secrets supplied by the overrides.
        assert sorted(copy.iter_sensitive_values()) == [
            "default-api-token",
            "default-pw",
            "read",
            "write",
        ]

        # 5. A bare `reload()` refreshes from the (updated) cascade while
        #    replaying the merged recorded overrides — the raw string through
        #    its `mode="before"` hook, the typed values through adoption.
        (tmp_path / ".env.dev").write_text("ASM_DB_PORT=6500\nASM_DB_HOST=dev-host-v2\n")
        monkeypatch.setenv("ASM_WORKERS", "4")
        _lifecycle_calls.clear()

        copy.reload()

        assert copy.app_name == "hotfix"
        assert copy.db.port == 6600
        assert copy.db.host == "dev-host-v2"
        assert copy.workers == 4
        assert [token.get_secret_value() for token in copy.scopes] == ["read", "write"]
        assert copy.field_sources["app_name"] == "override"
        assert copy.field_sources["workers"] == "environ"
        assert copy.db.field_sources == {"host": "dotenv", "port": "override"}
        assert _lifecycle_calls == ["app_name.before", "app_name.after", "db.port"]
        # Neither earlier immutable copy moved.
        assert config.app_name == "hotfix"
        assert config.db.port == 6544
        assert config.db.host == "base-host"
        assert config.workers == 3

        # 6. A failed `reload()` rolls back: values, provenance, and the
        #    recorded overrides stay exactly as they were, and no secret
        #    reaches the error chain.
        monkeypatch.setenv("ASM_WORKERS", "0")
        sources_before = dict(copy.field_sources)
        db_sources_before = dict(copy.db.field_sources)

        try:
            raise ValueError("ambient caller failure")
        except ValueError:
            with pytest.raises(ConstraintViolationError) as exc_info:
                copy.reload()

        assert_secret_absent_from_chain(exc_info.value, "default-api-token", "default-pw")
        assert copy.app_name == "hotfix"
        assert copy.db.port == 6600
        assert copy.db.host == "dev-host-v2"
        assert copy.workers == 4
        assert dict(copy.field_sources) == sources_before
        assert dict(copy.db.field_sources) == db_sources_before
        with pytest.raises(TypeError, match="recorded overrides"):
            pickle.dumps(copy)
        monkeypatch.setenv("ASM_WORKERS", "4")

        # 7. `reload(overrides={})` clears the record: every leaf falls back
        #    to the cascade and defaults, and the copy becomes picklable up
        #    to its own SecretStr fields' independent guard.
        _lifecycle_calls.clear()

        copy.reload(overrides={})

        assert copy.app_name == "local-name"
        assert copy.field_sources["app_name"] == "dotenv"
        assert copy.db.port == 6500
        assert copy.db.field_sources["port"] == "dotenv"
        assert copy.scopes == []
        assert copy.field_sources["scopes"] == "default"

        restored_db = pickle.loads(pickle.dumps(copy.db))
        assert restored_db.port == 6500
        assert restored_db.host == "dev-host-v2"
        assert dict(restored_db.field_sources) == dict(copy.db.field_sources)
        with pytest.raises(TypeError, match="SecretStr"):
            pickle.dumps(copy)
        # The first copy kept its own record and still refuses pickling.
        with pytest.raises(TypeError, match="recorded overrides"):
            pickle.dumps(config)


class TestOptionalNestedSectionOverrides:
    """`Optional[NestedConfig]` activation, deactivation, cloning, and provenance
    across `load(..., overrides=...)` and `with_overrides()`."""

    def test_load_overrides_activates_and_deactivates_optional_section(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class OptCache(DotEnvConfig):
            env_prefix = "OVR_OPT_CACHE_"
            host: str = Field(default="localhost")
            port: int = Field(default=6379)

        class ReqDb(DotEnvConfig):
            env_prefix = "OVR_REQ_DB_"
            host: str = Field(default="db.local")

        class App(DotEnvConfig):
            env_prefix = "OVR_OPT_APP_"
            name: str = Field(default="svc")
            db: ReqDb = Field(default_factory=ReqDb)
            cache: OptCache | None = Field(default=None)

        # Mapping override activates the optional section even when zero env vars are set.
        activated = App.load(read_dotfiles=False, overrides={"cache": {"host": "override-host"}})
        assert activated.cache is not None
        assert activated.cache.is_loaded is True
        assert activated.cache.host == "override-host"
        assert activated.cache.port == 6379
        assert dict(activated.cache.field_sources) == {"host": "override", "port": "default"}
        assert dict(activated.cache.field_env_vars) == {"host": None, "port": None}
        assert "cache" not in activated.field_env_vars

        # Partial mapping override merges cleanly with env/dotenv siblings.
        (tmp_path / ".env").write_text("OVR_OPT_CACHE_PORT=6381\n")
        merged = App.load(
            env_dir=tmp_path, load_local=False, overrides={"cache": {"host": "override-host"}}
        )
        assert merged.cache is not None
        assert merged.cache.host == "override-host"
        assert merged.cache.port == 6381
        assert dict(merged.cache.field_sources) == {"host": "override", "port": "dotenv"}
        assert dict(merged.cache.field_env_vars) == {
            "host": None,
            "port": "OVR_OPT_CACHE_PORT",
        }

        # Empty mapping override activates the optional section with defaults/cascade.
        empty_activated = App.load(read_dotfiles=False, overrides={"cache": {}})
        assert empty_activated.cache is not None
        assert empty_activated.cache.is_loaded is True
        assert empty_activated.cache.host == "localhost"

        # Explicit None deactivates the optional section even when env vars are set.
        monkeypatch.setenv("OVR_OPT_CACHE_HOST", "env-host")
        deactivated = App.load(env_dir=tmp_path, load_local=False, overrides={"cache": None})
        assert deactivated.cache is None
        assert "cache" not in deactivated.field_sources
        assert "cache" not in deactivated.fields_set

        # None on a non-optional nested section still fails fast with TypeError before I/O.
        with pytest.raises(TypeError, match="must be a mapping of field names"):
            App.load(env_dir=tmp_path / "missing-dir", overrides={"db": None})

        # Invalid non-mapping value for an optional section fails fast with TypeError.
        with pytest.raises(TypeError, match="must be a mapping of field names or None"):
            App.load(env_dir=tmp_path / "missing-dir", overrides={"cache": "bad"})
        with pytest.raises(TypeError, match="must be a mapping of field names or None"):
            App.load(env_dir=tmp_path / "missing-dir", overrides={"cache": OptCache()})

    def test_with_overrides_transitions_optional_section_immutably_with_policies_and_hooks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        hook_order: list[str] = []

        class OptMetrics(DotEnvConfig):
            env_prefix = "OVR_WO_METRICS_"
            host: str = Field(default="metrics.local")
            port: int = Field(default=9090)
            ratio: float = Field(default=1.0)

            def post_load(self) -> None:
                hook_order.append(f"metrics:{self.host}")

        class App(DotEnvConfig):
            env_prefix = "OVR_WO_APP_"
            strip_strings = True
            allow_non_finite = False
            name: str = Field(default="app")
            metrics: OptMetrics | None = Field(default=None)

            def post_load(self) -> None:
                hook_order.append(f"root:{'none' if self.metrics is None else self.metrics.host}")

        # 1. Start inactive (metrics is None): cloning for an unrelated leaf override is safe.
        base = App.load(read_dotfiles=False)
        assert base.metrics is None
        renamed = base.with_overrides(name="  renamed  ")
        assert renamed.name == "renamed"
        assert renamed.metrics is None

        # 2. Activating from None materializes a fresh loaded section with inherited policies
        #    and runs post_load() on the newly activated section then root, without mutating base.
        hook_order.clear()
        activated = base.with_overrides({"metrics": {"host": "  otel.prod  "}})
        assert base.metrics is None
        assert activated.metrics is not None
        assert activated.metrics.is_loaded is True
        assert activated.metrics.host == "otel.prod"
        assert activated.metrics.port == 9090
        assert dict(activated.metrics.field_sources) == {
            "host": "override",
            "port": "default",
            "ratio": "default",
        }
        # The activated section publishes its own map, and the container never
        # appears on the parent's.
        assert dict(activated.metrics.field_env_vars) == {
            "host": None,
            "port": None,
            "ratio": None,
        }
        assert "metrics" not in activated.field_env_vars
        assert hook_order == ["metrics:otel.prod", "root:otel.prod"]

        # Inherited allow_non_finite=False is enforced when activating from None.
        with pytest.raises(ConstraintViolationError) as exc_info:
            base.with_overrides({"metrics": {"ratio": float("nan")}})
        assert exc_info.value.constraint == "finite"
        assert base.metrics is None

        # 3. Partial override on an already-active optional section deep-clones without mutation.
        hook_order.clear()
        updated = activated.with_overrides({"metrics": {"port": 9191}})
        assert activated.metrics.port == 9090
        assert updated.metrics is not None
        assert updated.metrics is not activated.metrics
        assert updated.metrics.host == "otel.prod"
        assert updated.metrics.port == 9191
        assert dict(updated.metrics.field_sources) == {
            "host": "override",
            "port": "override",
            "ratio": "default",
        }
        assert hook_order == ["metrics:otel.prod", "root:otel.prod"]

        # 4. Deactivating an active optional section to None leaves the source untouched
        #    and records the deactivation for reload().
        hook_order.clear()
        deactivated = updated.with_overrides({"metrics": None})
        assert deactivated.metrics is None
        assert updated.metrics is not None
        assert updated.metrics.host == "otel.prod"
        assert hook_order == ["root:none"]

        monkeypatch.setenv("OVR_WO_METRICS_HOST", "env-metrics")
        deactivated.reload()
        assert deactivated.metrics is None
        deactivated.reload(overrides={})
        assert deactivated.metrics is not None
        assert deactivated.metrics.host == "env-metrics"

    def test_activated_optional_section_hook_sees_the_root_load_parameters(self) -> None:
        seen: list[LoadParams] = []

        class OptSection(DotEnvConfig):
            env_prefix = "OVR_ACT_PARAMS_OPT_"
            host: str = Field(default="localhost")

            def post_load(self) -> None:
                seen.append(self.loaded_with())

        class App(DotEnvConfig):
            env_prefix = "OVR_ACT_PARAMS_APP_"
            metrics: OptSection | None = Field(default=None)

        base = App.load(env="prod", read_dotfiles=False)
        assert base.metrics is None

        activated = base.with_overrides({"metrics": {"host": "otel.prod"}})

        assert activated.metrics is not None
        assert len(seen) == 1
        assert seen[0] is base.loaded_with()
        assert activated.loaded_with() is base.loaded_with()
        assert activated.metrics.loaded_with() is base.loaded_with()


class TestTypedDateTemporalFiniteAndCaseInsensitiveOverrides:
    """Typed overrides enforce `date` vs `datetime`, temporal bounds, finiteness,
    and `case_sensitive=False` canonicalization consistently with `load()`."""

    def test_date_override_accepts_date_and_rejects_datetime_scalar_and_collection(self) -> None:
        class Schedule(DotEnvConfig):
            env_prefix = "OVR_DATE_"
            day: date = Field(default=date(2025, 1, 1))
            optional_day: date | None = Field(default=None)
            started: datetime = Field(default=datetime(2025, 1, 1, tzinfo=UTC))
            holidays: list[date] = Field(default_factory=list)
            window: tuple[date, datetime] = Field(
                default=(date(2025, 1, 1), datetime(2025, 1, 2, tzinfo=UTC))
            )

        cfg = Schedule.load_from_dict({})
        target_day = date(2025, 6, 15)
        target_dt = datetime(2025, 6, 15, 12, 0, tzinfo=UTC)

        copy = cfg.with_overrides(
            day=target_day,
            optional_day=target_day,
            started=target_dt,
            holidays=[target_day],
            window=(target_day, target_dt),
        )
        assert copy.day == target_day
        assert copy.optional_day == target_day
        assert copy.started == target_dt
        assert copy.holidays == [target_day]
        assert copy.window == (target_day, target_dt)
        assert copy.with_overrides(optional_day=None).optional_day is None

        # datetime is a subclass of date in Python — must be rejected on date fields.
        with pytest.raises(TypeCoercionError, match="does not match"):
            cfg.with_overrides(day=target_dt)
        with pytest.raises(TypeCoercionError, match="does not match"):
            cfg.with_overrides(optional_day=target_dt)
        with pytest.raises(TypeCoercionError, match="does not match"):
            cfg.with_overrides(holidays=[target_dt])
        with pytest.raises(TypeCoercionError, match="does not match"):
            cfg.with_overrides(window=(target_dt, target_dt))

        # Bare date must be rejected on datetime fields.
        with pytest.raises(TypeCoercionError, match="does not match"):
            cfg.with_overrides(started=target_day)
        with pytest.raises(TypeCoercionError, match="does not match"):
            cfg.with_overrides(window=(target_day, target_day))

    def test_temporal_bounds_and_naive_aware_mismatch_on_typed_overrides(self) -> None:
        class BoundedTemporal(DotEnvConfig):
            env_prefix = "OVR_TEMP_"
            day: date = Field(
                default=date(2025, 6, 1),
                ge=date(2025, 1, 1),
                le=date(2025, 12, 31),
            )
            at: datetime = Field(
                default=datetime(2025, 6, 1, tzinfo=UTC),
                ge=datetime(2025, 1, 1, tzinfo=UTC),
            )
            timeout: timedelta = Field(
                default=timedelta(seconds=30),
                gt=timedelta(seconds=5),
                lt=timedelta(minutes=5),
            )

        cfg = BoundedTemporal.load_from_dict({})

        with pytest.raises(ConstraintViolationError) as day_err:
            cfg.with_overrides(day=date(2024, 12, 31))
        assert day_err.value.constraint == "ge=2025-01-01"

        # Naive datetime against aware bound raises ConstraintViolationError, never TypeError.
        with pytest.raises(ConstraintViolationError):
            cfg.with_overrides(
                at=datetime(2025, 6, 1, 12, 0)  # noqa: DTZ001 — intentionally naive to test mismatch
            )

        with pytest.raises(ConstraintViolationError) as td_err:
            cfg.with_overrides(timeout=timedelta(seconds=5))
        assert td_err.value.constraint.startswith("gt=")

        # validate=False bypasses built-in temporal bounds cleanly.
        unvalidated = cfg.with_overrides(
            day=date(2024, 12, 31), timeout=timedelta(seconds=1), validate=False
        )
        assert unvalidated.day == date(2024, 12, 31)
        assert unvalidated.timeout == timedelta(seconds=1)

    def test_finiteness_policy_and_field_finite_reject_typed_non_finite_overrides(self) -> None:
        class StrictChild(DotEnvConfig):
            env_prefix = "OVR_FIN_CHILD_"
            weight: float = Field(default=1.0)

        class StrictNumbers(DotEnvConfig):
            env_prefix = "OVR_FIN_"
            allow_non_finite = False
            rate: float = Field(default=0.5)
            amount: Decimal = Field(default=Decimal("1.0"))
            child: StrictChild = Field(default_factory=StrictChild)

        class FieldFiniteOnly(DotEnvConfig):
            env_prefix = "OVR_FIN_FIELD_"
            ratio: float = Field(default=1.0, finite=True)

        cfg = StrictNumbers.load_from_dict({})
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ConstraintViolationError) as exc_info:
                cfg.with_overrides(rate=bad_val)
            assert exc_info.value.constraint == "finite"

        for bad_dec in (Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")):
            with pytest.raises(ConstraintViolationError) as exc_info:
                cfg.with_overrides(amount=bad_dec)
            assert exc_info.value.constraint == "finite"

        # Inherited allow_non_finite=False reaches nested section overrides too.
        with pytest.raises(ConstraintViolationError) as nested_err:
            cfg.with_overrides({"child": {"weight": float("nan")}})
        assert nested_err.value.constraint == "finite"

        # Layered load(overrides=...) and Field(finite=True) enforce the same rule.
        with pytest.raises(ConstraintViolationError) as load_err:
            StrictNumbers.load(read_dotfiles=False, overrides={"rate": float("inf")})
        assert load_err.value.constraint == "finite"

        field_cfg = FieldFiniteOnly.load_from_dict({})
        with pytest.raises(ConstraintViolationError) as field_err:
            field_cfg.with_overrides(ratio=float("nan"))
        assert field_err.value.constraint == "finite"

        # validate=False skips the built-in finiteness constraint.
        relaxed = cfg.with_overrides(rate=float("inf"), validate=False)
        assert relaxed.rate == float("inf")

    def test_case_insensitive_canonicalization_in_overrides(self) -> None:
        class Modes(DotEnvConfig):
            env_prefix = "OVR_CASE_"
            mode: Literal["PROD", "DEV"] = Field(default="DEV", case_sensitive=False)
            tier: str = Field(default="FREE", choices=["FREE", "PRO"], case_sensitive=False)

        cfg = Modes.load_from_dict({})
        updated = cfg.with_overrides(mode="prod", tier="pro")
        assert updated.mode == "PROD"
        assert updated.tier == "PRO"
        assert dict(updated.field_sources) == {"mode": "override", "tier": "override"}

        # validate=False still canonicalizes matching spellings consistently.
        unvalidated = cfg.with_overrides(mode="prod", tier="pro", validate=False)
        assert unvalidated.mode == "PROD"
        assert unvalidated.tier == "PRO"

        # Layered load(overrides=...) canonicalizes and records "override".
        loaded = Modes.load(read_dotfiles=False, overrides={"mode": "prod", "tier": "pro"})
        assert loaded.mode == "PROD"
        assert loaded.tier == "PRO"
        assert dict(loaded.field_sources) == {"mode": "override", "tier": "override"}


class TestNestedSensitiveSectionOverrides:
    """Overrides on a sensitive section keep it sensitive end to end.

    A section mounted with `Field(sensitive=True)`, a direct child extracted
    from one, and a section grafted under a non-sensitive field all resolve,
    mask, and clone their values under the same rule.
    """

    def test_a_nested_override_error_is_masked_and_leaves_the_source_untouched(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "OVR_NS_CREDS_"
            token: str = Field(min_length=40)

        class App(DotEnvConfig):
            env_prefix = "OVR_NS_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        app = App.load_from_dict({"OVR_NS_CREDS_TOKEN": "a" * 40})

        with pytest.raises(ConstraintViolationError) as exc_info:
            app.with_overrides({"creds": {"token": "hunter2-override"}})

        assert_secret_absent_from_chain(exc_info.value, "hunter2-override")
        assert app.creds.token == "a" * 40

    def test_a_layered_load_override_error_is_masked(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "OVR_NS_LAYERED_CREDS_"
            token: int = Field()

        class App(DotEnvConfig):
            env_prefix = "OVR_NS_LAYERED_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        with pytest.raises(TypeCoercionError) as exc_info:
            App.load(
                read_dotfiles=False,
                read_environ=False,
                overrides={"creds": {"token": "hunter2-layered"}},
            )

        assert exc_info.value.value == "**********"
        assert_secret_absent_from_chain(exc_info.value, "hunter2-layered")

    def test_an_overridden_section_copy_stays_sensitive(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "OVR_NS_COPY_CREDS_"
            token: str = Field(default="source-secret")

        class App(DotEnvConfig):
            env_prefix = "OVR_NS_COPY_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        app = App.load_from_dict({})
        copy = app.with_overrides({"creds": {"token": "override-secret"}})

        assert repr(copy.creds) == "Creds(token='**********')"
        assert list(copy.iter_sensitive_values()) == ["override-secret"]
        assert list(copy.creds.iter_sensitive_values()) == ["override-secret"]
        # A further override on the derived copy keeps masking too.
        assert repr(copy.creds.with_overrides(token="next-secret")) == "Creds(token='**********')"

    def test_a_direct_child_override_masks_and_preserves_sensitivity(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "OVR_NS_CHILD_CREDS_"
            token: str = Field(min_length=40)

        class App(DotEnvConfig):
            env_prefix = "OVR_NS_CHILD_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        child = App.load_from_dict({"OVR_NS_CHILD_CREDS_TOKEN": "a" * 40}).creds

        with pytest.raises(ConstraintViolationError) as exc_info:
            child.with_overrides(token="hunter2-child")
        assert_secret_absent_from_chain(exc_info.value, "hunter2-child")

        copy = child.with_overrides(token="b" * 40)
        assert repr(copy) == "Creds(token='**********')"
        assert list(copy.iter_sensitive_values()) == ["b" * 40]

    def test_activating_and_deactivating_an_optional_sensitive_section(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "OVR_NS_OPT_CREDS_"
            token: str = Field(default="activated-secret")

        class App(DotEnvConfig):
            env_prefix = "OVR_NS_OPT_"
            creds: Creds | None = Field(default=None, sensitive=True)

        app = App.load_from_dict({})
        activated = app.with_overrides({"creds": {"token": "activation-secret"}})

        assert activated.creds is not None
        assert repr(activated.creds) == "Creds(token='**********')"
        assert list(activated.creds.iter_sensitive_values()) == ["activation-secret"]

        deactivated = app.with_overrides({"creds": None})
        assert deactivated.creds is None

    def test_a_grafted_child_override_keeps_the_mount_it_came_from(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "OVR_NS_GRAFT_CREDS_"
            token: str = Field(default="graft-source-secret")

        class SecretRoot(DotEnvConfig):
            env_prefix = "OVR_NS_GRAFT_SECRET_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        class PublicRoot(DotEnvConfig):
            env_prefix = "OVR_NS_GRAFT_PUBLIC_"
            creds: Creds | None = Field(default=None)

        public = PublicRoot.load_from_dict({})
        public.creds = SecretRoot.load_from_dict({}).creds

        copy = public.with_overrides({"creds": {"token": "graft-override-secret"}})

        assert copy.creds is not None
        assert repr(copy.creds) == "Creds(token='**********')"
        assert list(copy.iter_sensitive_values()) == ["graft-override-secret"]
        assert list(copy.creds.iter_sensitive_values()) == ["graft-override-secret"]

    def test_a_failed_activation_does_not_finalize_a_shared_default_resource(self) -> None:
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

        class Section(DotEnvConfig):
            creds: Creds | None = Field(default_factory=lambda: shared, sensitive=True)
            port: int = Field()

        class App(DotEnvConfig):
            section: Section | None = Field(default=None)

        app = App.load_from_dict({})
        with pytest.raises(TypeCoercionError):
            app.with_overrides({"section": {"port": "not-an-int"}})
        gc.collect()

        assert resource.closed is False

        activated = app.with_overrides({"section": {"port": 1}})
        assert activated.section is not None
        assert activated.section.creds is not None
        assert repr(activated.section.creds) == "Creds(token='**********')"
        assert list(activated.section.creds.iter_sensitive_values()) == ["shared-secret"]
        assert resource.closed is False


class TestWithOverridesNonBoolValidate:
    """with_overrides() rejects non-bool validate before override validation or cloning."""

    @pytest.mark.parametrize(
        "invalid",
        ["false", 0, ["hunter2"]],
        ids=["str", "int", "list"],
    )
    def test_rejects_non_bool_validate_before_applying_overrides(self, invalid: Any) -> None:
        config = _loaded_root()

        with pytest.raises(TypeError) as exc_info:
            config.with_overrides({"missing": "hunter2"}, validate=invalid)

        message = str(exc_info.value)
        assert "validate" in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")
        assert config.name == "base"
