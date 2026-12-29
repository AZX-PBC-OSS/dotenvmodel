"""Behavioural tests for the public schema introspection surface.

`FieldSpec` and the `iter_fields()` / `env_var_names()` / `env_prefixes()`
classmethods expose the exact leaves `load()` reads without reaching into
private schema internals, and `iter_sensitive_values()` yields the plaintext
secrets those leaves hold.
"""

import logging
import threading
import types
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum, StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import ParseResult
from uuid import UUID

import pytest

from dotenvmodel import (
    BaseDsn,
    DotEnvConfig,
    Field,
    FieldDescription,
    FieldSpec,
    HttpUrl,
    Json,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    ValidatorContext,
    field_validator,
)
from dotenvmodel.fields import _MISSING


class _Section(DotEnvConfig):
    env_prefix = "APP_SECTION_"
    port: int = Field(default=10)
    label: str = Field(default="section-label", alias="SECTION_LABEL")


type _SectionAlias = _Section
type _SecretTupleAlias = tuple[str, list[SecretStr]]


class _Outer(DotEnvConfig):
    env_prefix = "APP_"
    name: str = Field(default="outer")
    section: _Section = Field(default_factory=_Section)


# PEP 695 aliases keep the self- and mutual-references lazy, so these cyclic
# trees are declared the way a user would declare them.
type _IndirectCycleChild = _IndirectCycleSection | None
type _IndirectCycleParent = _IndirectCycleRoot | None


class _IndirectCycleRoot(DotEnvConfig):
    env_prefix = "CYCLE_ROOT_"
    child: _IndirectCycleChild = Field(default=None)


class _IndirectCycleSection(DotEnvConfig):
    env_prefix = "CYCLE_SECTION_"
    parent: _IndirectCycleParent = Field(default=None)


type _SelfCycleChild = _SelfCycle | None


class _SelfCycle(DotEnvConfig):
    env_prefix = "SELF_CYCLE_"
    child: _SelfCycleChild = Field(default=None)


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

        with pytest.raises(AttributeError):
            spec.env_vars = ("OTHER",)  # type: ignore[misc]  # ty: ignore[invalid-assignment]

    def test_primary_name_is_the_first_declared_name(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            api_key: str = Field(default="", alias=["NEW_KEY", "OLD_KEY"])
            plain: str = Field(default="")

        api_key, plain = Config.iter_fields()

        assert api_key.env_vars == ("NEW_KEY", "OLD_KEY")
        assert api_key.env_var == "NEW_KEY"
        assert plain.env_vars == ("APP_PLAIN",)
        assert plain.env_var == "APP_PLAIN"

    def test_spec_equality_is_stable_across_class_policies(self) -> None:
        class DefaultPolicy(DotEnvConfig):
            token: SecretStr = Field(default=SecretStr("x"))

        class CustomPolicy(DotEnvConfig):
            url_unquote_secrets = False
            interpolate_values = False
            token: SecretStr = Field(default=SecretStr("x"))

        assert next(DefaultPolicy.iter_fields()) == next(DefaultPolicy.iter_fields())
        assert next(CustomPolicy.iter_fields()) == next(CustomPolicy.iter_fields())
        assert next(DefaultPolicy.iter_fields()) != next(CustomPolicy.iter_fields())
        assert next(DefaultPolicy.iter_fields()).field_info != "not-a-field-info"

    def test_mutating_spec_field_info_does_not_mutate_class_declaration(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            mode: str = Field(default="dev", choices=["dev", "prod"])

        (spec,) = Config.iter_fields()
        spec.field_info.alias = "MUTATED_ALIAS"
        assert spec.field_info.choices is not None
        spec.field_info.choices.append("injected")

        (fresh_spec,) = Config.iter_fields()
        assert fresh_spec.env_var == "APP_MODE"
        assert fresh_spec.field_info.alias is None
        assert fresh_spec.field_info.choices == ["dev", "prod"]
        assert Config.get_fields()["mode"][1].alias is None
        assert Config.get_fields()["mode"][1].choices == ["dev", "prod"]

        loaded = Config.load_from_dict({"APP_MODE": "prod", "MUTATED_ALIAS": "injected"})
        assert loaded.mode == "prod"


class _OpaqueMetadataValue:
    """Custom metadata object that fails if an inspection path copies or reduces it."""

    def __init__(self) -> None:
        self.deepcopy_calls = 0

    def __deepcopy__(self, memo: dict[int, Any]) -> object:
        self.deepcopy_calls += 1
        raise AssertionError("inspection must not deep-copy opaque metadata")

    def __copy__(self) -> object:
        raise AssertionError("inspection must not shallow-copy opaque metadata")

    def __reduce__(self) -> str | tuple[Any, ...]:
        raise AssertionError("inspection must not reduce opaque metadata")


class TestFieldInfoSnapshots:
    """Public inspection surfaces return isolated snapshots, never live declarations."""

    def test_get_fields_returns_fresh_dict_and_distinct_field_info(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            host: str = Field(default="localhost")
            token: str = Field()

        first = Config.get_fields()
        second = Config.get_fields()

        assert first is not second
        assert list(first) == ["host", "token"]
        assert first["host"][0] is str
        assert first["token"][0] is str
        assert first["host"][1] is not second["host"][1]
        assert first == second
        assert first["token"][1].required is True
        assert first["token"][1].default is _MISSING

    def test_mutating_snapshot_scalars_does_not_alter_schema_load_or_rendering(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            mode: str = Field(default="dev", choices=["dev", "prod"])
            ratio: float = Field(default=1.5, finite=True)
            token: str = Field(default="top-secret-value", sensitive=True)

        baseline_describe = Config.describe()
        baseline_example = Config.generate_env_example()
        snapshot = Config.get_fields()
        snapshot["mode"][1].default = "prod"
        snapshot["mode"][1].alias = "HACKED_MODE"
        snapshot["mode"][1].required = True
        snapshot["ratio"][1].finite = False
        snapshot["ratio"][1].url_unquote = False
        snapshot["ratio"][1].interpolate = False
        snapshot["token"][1].sensitive = False

        fresh = Config.get_fields()
        assert fresh["mode"][1].default == "dev"
        assert fresh["mode"][1].alias is None
        assert fresh["mode"][1].required is False
        assert fresh["ratio"][1].finite is True
        assert fresh["ratio"][1].url_unquote is True
        assert fresh["ratio"][1].interpolate is True
        assert fresh["token"][1].sensitive is True
        assert next(Config.iter_fields()).env_vars == ("APP_MODE",)

        assert Config.load_from_dict({}).mode == "dev"
        loaded = Config.load_from_dict({"APP_MODE": "prod"})
        assert loaded.mode == "prod"
        assert loaded.ratio == 1.5
        assert "top-secret-value" not in repr(loaded)
        assert Config.describe() == baseline_describe
        assert Config.generate_env_example() == baseline_example
        assert "top-secret-value" not in Config.describe()
        assert "top-secret-value" not in Config.generate_env_example()

    def test_mutating_snapshot_nested_containers_does_not_alter_schema_or_loading(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            limits: dict[str, list[int]] = Field(default={"cpu": [1, 2]})
            route: dict[str, str] = Field(
                default={"name": "a"}, choices=[{"name": "a"}, {"name": "b"}]
            )
            tagged: str = Field(
                default="x", metadata={"owner": ["platform"], "nested": {"regions": ["us"]}}
            )

        baseline_describe = Config.describe()
        snapshot = Config.get_fields()
        snapshot["limits"][1].default["cpu"].append(9)
        route_choices = snapshot["route"][1].choices
        assert route_choices is not None
        route_choices[0]["name"] = "mutated"
        route_choices.append({"name": "injected"})
        snapshot["tagged"][1].metadata["owner"].append("mutated")
        snapshot["tagged"][1].metadata["nested"]["regions"].append("eu")

        fresh = Config.get_fields()
        assert fresh["limits"][1].default == {"cpu": [1, 2]}
        assert fresh["route"][1].choices == [{"name": "a"}, {"name": "b"}]
        assert fresh["tagged"][1].metadata == {
            "owner": ["platform"],
            "nested": {"regions": ["us"]},
        }
        loaded = Config.load_from_dict({})
        assert loaded.limits == {"cpu": [1, 2]}
        assert loaded.route == {"name": "a"}
        assert Config.describe() == baseline_describe
        assert "mutated" not in Config.describe()

    def test_iter_fields_snapshot_isolates_mutables_and_preserves_validator_identity(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            hosts: list[str] = Field(default=["a"])
            mode: str = Field(default="dev", choices=["dev", "prod"])
            tagged: str = Field(default="x", metadata={"tags": ["one"]})

            @field_validator("tagged")
            def uppercase(self, value: str, ctx: ValidatorContext) -> str:
                return value.upper()

        hosts_spec, mode_spec, tagged_spec = Config.iter_fields()
        declared_tagged = Config.get_fields()["tagged"][1]
        assert declared_tagged.after_validators
        assert tagged_spec.field_info.after_validators[0] is declared_tagged.after_validators[0]
        assert tagged_spec.field_info.after_validators is not declared_tagged.after_validators

        hosts_spec.field_info.default.append("mutated")
        mode_choices = mode_spec.field_info.choices
        assert mode_choices is not None
        mode_choices.append("injected")
        tagged_spec.field_info.metadata["tags"].append("mutated")
        declared_hooks = list(tagged_spec.field_info.after_validators)
        tagged_spec.field_info.after_validators.clear()
        tagged_spec.field_info.after_validators.extend(declared_hooks)
        tagged_spec.field_info.after_validators.append(declared_hooks[0])

        fresh_hosts, fresh_mode, fresh_tagged = Config.iter_fields()
        assert fresh_hosts.field_info.default == ["a"]
        assert fresh_mode.field_info.choices == ["dev", "prod"]
        assert fresh_tagged.field_info.metadata == {"tags": ["one"]}
        assert len(fresh_tagged.field_info.after_validators) == 1
        assert fresh_tagged.field_info.after_validators[0] is declared_hooks[0]
        assert fresh_tagged.field_info.before_validators == []
        loaded = Config.load_from_dict({"APP_TAGGED": "abc"})
        assert loaded.tagged == "ABC"
        assert loaded.hosts == ["a"]

    def test_iter_fields_snapshot_scalar_mutation_does_not_alter_schema_or_redaction(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            token: str = Field(default="top-secret-value", sensitive=True)
            ratio: float = Field(default=1.5, finite=True)

        baseline_describe = Config.describe()
        baseline_example = Config.generate_env_example()
        token_spec, ratio_spec = Config.iter_fields()
        token_spec.field_info.default = "mutated"
        token_spec.field_info.sensitive = False
        token_spec.field_info.required = True
        token_spec.field_info.alias = "MUTATED_ALIAS"
        ratio_spec.field_info.finite = False
        ratio_spec.field_info.url_unquote = False
        ratio_spec.field_info.interpolate = False

        fresh_token, fresh_ratio = Config.iter_fields()
        assert fresh_token.field_info.default == "top-secret-value"
        assert fresh_token.field_info.sensitive is True
        assert fresh_token.field_info.required is False
        assert fresh_token.field_info.alias is None
        assert fresh_ratio.field_info.finite is True
        assert fresh_ratio.field_info.url_unquote is True
        assert fresh_ratio.field_info.interpolate is True
        loaded = Config.load_from_dict({})
        assert loaded.token == "top-secret-value"
        assert "top-secret-value" not in repr(loaded)
        assert Config.describe() == baseline_describe
        assert Config.generate_env_example() == baseline_example

    def test_iter_fields_resolves_policies_while_get_fields_keeps_declared_state(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "CREDS_"
            token: SecretStr = Field()

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            url_unquote_secrets = False
            interpolate_values = False
            allow_non_finite = False
            creds: Creds = Field(default_factory=Creds, sensitive=True)
            ratio: float = Field(default=1.0)
            pinned_ratio: float = Field(default=2.0, finite=False)

        declared = Config.get_fields()
        assert declared["ratio"][1].finite is None
        assert declared["ratio"][1].url_unquote is True
        assert declared["ratio"][1].interpolate is True
        assert declared["pinned_ratio"][1].finite is False
        assert declared["creds"][1].sensitive is True
        assert Creds.get_fields()["token"][1].sensitive is False

        specs = {spec.dotted_name: spec for spec in Config.iter_fields()}
        ratio_info = specs["ratio"].field_info
        assert ratio_info.url_unquote is False
        assert ratio_info.interpolate is False
        assert ratio_info.finite is True
        assert specs["pinned_ratio"].field_info.finite is False
        assert specs["creds.token"].field_info.sensitive is True
        assert Creds.get_fields()["token"][1].sensitive is False

        specs["creds.token"].field_info.sensitive = False
        fresh = {spec.dotted_name: spec for spec in Config.iter_fields()}
        assert fresh["creds.token"].field_info.sensitive is True
        assert Creds.get_fields()["token"][1].sensitive is False

    def test_get_fields_and_iter_fields_share_opaque_metadata_without_deepcopy(self) -> None:
        lock = threading.Lock()
        module = types.ModuleType("opaque_module")
        opaque = _OpaqueMetadataValue()
        owners = ["platform"]
        regions = ["us"]
        nested = {"regions": regions}
        calls: list[str] = []

        def make_default() -> str:
            calls.append("factory")
            return "generated"

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            value: str = Field(
                default_factory=make_default,
                metadata={
                    "lock": lock,
                    "module": module,
                    "opaque": opaque,
                    "owners": owners,
                    "nested": nested,
                },
            )

            @field_validator("value")
            def track(self, value: str, ctx: ValidatorContext) -> str:
                calls.append("validator")
                return value

        field_info = Config.get_fields()["value"][1]
        (spec,) = Config.iter_fields()
        for info in (field_info, spec.field_info):
            assert info.metadata["lock"] is lock
            assert info.metadata["module"] is module
            assert info.metadata["opaque"] is opaque
            assert info.metadata["owners"] is not owners
            assert info.metadata["owners"] == ["platform"]
            assert info.metadata["nested"] is not nested
            assert info.metadata["nested"]["regions"] is not regions
            info.metadata["owners"].append("mutated")
            info.metadata["nested"]["regions"].append("eu")

        assert opaque.deepcopy_calls == 0
        assert owners == ["platform"]
        assert regions == ["us"]
        assert nested == {"regions": ["us"]}
        assert calls == []
        assert Config.get_fields()["value"][1].metadata["owners"] == ["platform"]
        assert Config.get_fields()["value"][1].metadata["nested"] == {"regions": ["us"]}
        assert Config.load_from_dict({}).value == "generated"
        assert calls == ["factory", "validator"]

    def test_snapshot_copies_cyclic_mutable_containers_without_recursion(self) -> None:
        loop: list[Any] = []
        loop.append(loop)
        mapping: dict[str, Any] = {}
        mapping["self"] = mapping
        tuple_loop: list[Any] = []
        tuple_value = (tuple_loop,)
        tuple_loop.append(tuple_value)
        proxy_loop: dict[str, Any] = {}
        proxy_value = types.MappingProxyType(proxy_loop)
        proxy_loop["self"] = proxy_value

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            value: object = Field(
                default=loop,
                metadata={
                    "loop": loop,
                    "mapping": mapping,
                    "tuple_cycle": tuple_value,
                    "proxy_cycle": proxy_value,
                },
            )

        for info in (Config.get_fields()["value"][1], next(Config.iter_fields()).field_info):
            assert info.default is not loop
            assert info.default[0] is info.default
            assert info.metadata["loop"] is not loop
            assert info.metadata["loop"][0] is info.metadata["loop"]
            assert info.metadata["mapping"] is not mapping
            assert info.metadata["mapping"]["self"] is info.metadata["mapping"]
            copied_tuple = info.metadata["tuple_cycle"]
            assert copied_tuple is not tuple_value
            assert copied_tuple[0] is not tuple_loop
            assert copied_tuple[0][0] is copied_tuple
            copied_proxy = info.metadata["proxy_cycle"]
            assert copied_proxy is not proxy_value
            assert copied_proxy["self"] is copied_proxy

    def test_set_bytearray_tuple_and_mapping_proxy_are_isolated(self) -> None:
        tags = {"one", "two"}
        payload = bytearray(b"abc")
        nested = ["original"]
        metadata = {
            "tags": tags,
            "payload": payload,
            "tuple": (nested,),
            "proxy": types.MappingProxyType({"nested": nested}),
        }

        class Config(DotEnvConfig):
            value: object = Field(default="x", metadata=metadata)

        tags.add("caller")
        payload.extend(b"caller")
        nested.append("caller")

        info = Config.get_fields()["value"][1]
        assert info.metadata["tags"] == {"one", "two"}
        assert info.metadata["payload"] == b"abc"
        assert info.metadata["tuple"] == (["original"],)
        assert info.metadata["proxy"] == {"nested": ["original"]}
        assert info.metadata["tags"] is not tags
        assert info.metadata["payload"] is not payload
        assert info.metadata["tuple"] is not metadata["tuple"]
        assert info.metadata["proxy"] is not metadata["proxy"]
        assert info.metadata["tuple"][0] is info.metadata["proxy"]["nested"]

        snapshot_payload: Any = info.metadata["payload"]
        info.metadata["tags"].add("snapshot")
        snapshot_payload.extend(b"snapshot")
        info.metadata["tuple"][0].append("snapshot")

        fresh = next(Config.iter_fields()).field_info
        assert fresh.metadata["tags"] == {"one", "two"}
        assert fresh.metadata["payload"] == b"abc"
        assert fresh.metadata["tuple"] == (["original"],)
        assert fresh.metadata["proxy"] == {"nested": ["original"]}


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

    def test_field_info_carries_the_owning_sections_resolved_finiteness(self) -> None:
        class Section(DotEnvConfig):
            ratio: float = Field(default=1.0)
            amount: Decimal = Field(default=Decimal("1"))

        class StrictRoot(DotEnvConfig):
            allow_non_finite = False
            section: Section = Field(default_factory=Section)
            permissive: float = Field(default=1.0, finite=False)

        specs = {spec.dotted_name: spec for spec in StrictRoot.iter_fields()}
        standalone = {spec.dotted_name: spec for spec in Section.iter_fields()}

        assert specs["section.ratio"].field_info.finite is True
        assert specs["section.amount"].field_info.finite is True
        assert specs["permissive"].field_info.finite is False
        assert standalone["ratio"].field_info.finite is False
        assert standalone["amount"].field_info.finite is False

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
        introspect: Callable[[type[DotEnvConfig]], object],
    ) -> None:
        with pytest.raises(
            ValueError,
            match=(
                r"cyclic nested configuration: "
                r"_IndirectCycleRoot -> _IndirectCycleSection -> _IndirectCycleRoot"
            ),
        ):
            introspect(_IndirectCycleRoot)

    def test_optional_section_leaves_are_walked_and_flagged_optional(self) -> None:
        class OptionalSection(DotEnvConfig):
            env_prefix = "APP_OPTIONAL_"
            token: SecretStr = Field()
            label: str = Field(default="x")

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            section: OptionalSection | None = Field(default=None)

        specs = list(Root.iter_fields())

        assert [spec.dotted_name for spec in specs] == ["section.token", "section.label"]
        assert [spec.optional_sections for spec in specs] == [("section",), ("section",)]
        # The section may legitimately be absent, so its leaves are not required…
        assert [spec.required for spec in specs] == [False, False]
        # …while `has_default` still reports each leaf's own declaration.
        assert [spec.has_default for spec in specs] == [False, True]

    def test_required_optional_section_leaves_reflect_requiredness_and_activation(self) -> None:
        class MixedSection(DotEnvConfig):
            env_prefix = "APP_MIXED_"
            token: SecretStr = Field()
            label: str = Field(default="x")

        class AllDefaultSection(DotEnvConfig):
            env_prefix = "APP_ALLDEF_"
            host: str = Field(default="localhost")
            port: int = Field(default=5432)

        class OuterWithRequiredInner(DotEnvConfig):
            env_prefix = "APP_OUTER_"
            inner: MixedSection | None = Field(...)

        class Root(DotEnvConfig):
            mixed: MixedSection | None = Field(...)
            all_default: AllDefaultSection | None = Field(...)
            absentable_outer: OuterWithRequiredInner | None = Field()

        by_name = {spec.dotted_name: spec for spec in Root.iter_fields()}

        # Required optional section with a required leaf: required leaf stays required.
        assert by_name["mixed.token"].optional_sections == ()
        assert by_name["mixed.token"].required is True
        assert by_name["mixed.token"].required_section_activation == ()
        assert by_name["mixed.label"].required is False
        assert by_name["mixed.label"].required_section_activation == ()

        # Required optional section with only defaulted leaves: activation is surfaced.
        assert by_name["all_default.host"].optional_sections == ()
        assert by_name["all_default.host"].required is False
        assert by_name["all_default.host"].required_section_activation == ("all_default",)
        assert by_name["all_default.port"].required_section_activation == ("all_default",)

        # Required inner section beneath an absentable outer section stays non-required.
        assert by_name["absentable_outer.inner.token"].optional_sections == ("absentable_outer",)
        assert by_name["absentable_outer.inner.token"].required is False
        assert by_name["absentable_outer.inner.token"].required_section_activation == ()

    def test_optional_self_cycle_raises_instead_of_recursing(self) -> None:
        with pytest.raises(
            ValueError, match="cyclic nested configuration: _SelfCycle -> _SelfCycle"
        ):
            list(_SelfCycle.iter_fields())


class TestEnvVarNames:
    """`env_var_names()` reports the names read by `iter_fields()` leaves."""

    def test_names_match_primary_names_for_single_alias_leaves(self) -> None:
        assert _Outer.env_var_names() == frozenset(spec.env_var for spec in _Outer.iter_fields())

    def test_optional_section_leaf_names_are_reported(self) -> None:
        class Root(DotEnvConfig):
            section: _Section | None = Field(default=None)

        assert Root.env_var_names() == frozenset({"APP_SECTION_PORT", "SECTION_LABEL"})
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

    def test_every_fallback_alias_is_a_reported_name(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            api_key: str = Field(default="", alias=["APP_NEW_KEY", "APP_OLD_KEY"])
            plain: str = Field(default="")

        assert Config.env_var_names() == frozenset({"APP_NEW_KEY", "APP_OLD_KEY", "APP_PLAIN"})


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

    def test_optional_section_prefix_is_reported_while_inactive(self) -> None:
        class Root(DotEnvConfig):
            section: _Section | None = Field(default=None)

        # The scope still covers the section's namespace while no leaf value
        # is set, so a strict unknown-key scan can recognise it.
        assert Root.env_prefixes() == frozenset({"APP_SECTION_"})


class TestDescribeFields:
    """`describe_fields()` returns the formatted documentation rows as values."""

    def test_returns_redacted_rows_in_declaration_order(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            port: int = Field(default=8000, description="Server port")
            token: SecretStr = Field(default=SecretStr("hunter2"))
            mode: str = Field(default="prod", choices=["prod", "staging"], sensitive=True)

        rows = Config.describe_fields()

        assert all(isinstance(row, FieldDescription) for row in rows)
        assert [row.env_var for row in rows] == ["APP_PORT", "APP_TOKEN", "APP_MODE"]
        assert rows[0].description == "Server port"
        # A rendered row is already redacted, never the raw declaration.
        assert rows[1].default == "<secret>"
        assert rows[2].default == "<secret>"
        assert "prod" not in rows[2].constraints
        assert "<secret>" in rows[2].constraints

    def test_recursive_false_emits_one_opaque_section_row(self) -> None:
        class Section(DotEnvConfig):
            env_prefix = "APP_DB_"
            host: str = Field(default="localhost")

        class Config(DotEnvConfig):
            db: Section = Field(default_factory=Section)

        (row,) = Config.describe_fields(recursive=False)

        assert row.env_var == "DB"
        assert row.field_name == "db"
        assert row.type_name == "Section"
        # Introspection never fabricates that section row.
        assert [spec.field_name for spec in Config.iter_fields(recursive=False)] == []
        assert [leaf.field_name for leaf in Config.describe_fields()] == ["db.host"]

    def test_dotenv_selects_loadable_values(self) -> None:
        class Config(DotEnvConfig):
            data_dir: Path = Field(default=Path("/srv/data"))

        (dotenv_row,) = Config.describe_fields(dotenv=True)
        (display_row,) = Config.describe_fields()

        assert dotenv_row.default == "/srv/data"
        assert display_row.default == "Path('/srv/data')"

    def test_include_validators_false_hides_hook_names(self) -> None:
        def my_check(value: object, ctx: object) -> object:
            return value

        class Config(DotEnvConfig):
            value: str = Field(
                default="x",
                # Loose hook signature: only its name reaches the constraints row.
                validator=my_check,
            )

        (with_validators,) = Config.describe_fields()
        (without_validators,) = Config.describe_fields(include_validators=False)

        assert "validator=my_check" in with_validators.constraints
        assert "validator=" not in without_validators.constraints


class _NestedCreds(DotEnvConfig):
    env_prefix = "NESTED_CREDS_"
    token: str = Field(default="plain-token")
    labels: list[str] = Field(default_factory=lambda: ["first"])


type _NestedCredsAlias = _NestedCreds
type _MaybeNestedCreds = _NestedCreds | None


class _PlainSensitiveNestedRoot(DotEnvConfig):
    env_prefix = "NESTED_PLAIN_"
    creds: _NestedCreds = Field(default_factory=_NestedCreds, sensitive=True)


class _AliasedSensitiveNestedRoot(DotEnvConfig):
    env_prefix = "NESTED_ALIASED_"
    creds: _NestedCredsAlias = Field(default_factory=_NestedCreds, sensitive=True)


class _OptionalSensitiveNestedRoot(DotEnvConfig):
    env_prefix = "NESTED_OPTIONAL_"
    creds: _MaybeNestedCreds = Field(default=None, sensitive=True)


class _NestedInner(DotEnvConfig):
    env_prefix = "NESTED_INNER_"
    token: str = Field(default="inner-token")


class _NestedMiddle(DotEnvConfig):
    env_prefix = "NESTED_MIDDLE_"
    inner: _NestedInner = Field(default_factory=_NestedInner)


class _DeepSensitiveNestedRoot(DotEnvConfig):
    env_prefix = "NESTED_DEEP_"
    middle: _NestedMiddle = Field(default_factory=_NestedMiddle, sensitive=True)


class TestNestedSensitiveSectionIntrospection:
    """A section declared `sensitive=True` covers every leaf inside it."""

    @pytest.mark.parametrize(
        "root",
        [
            _PlainSensitiveNestedRoot,
            _AliasedSensitiveNestedRoot,
            _OptionalSensitiveNestedRoot,
            _DeepSensitiveNestedRoot,
        ],
        ids=["plain", "pep695-aliased", "optional", "multi-level"],
    )
    def test_every_leaf_inherits_the_container_sensitivity(self, root: type[DotEnvConfig]) -> None:
        specs = list(root.iter_fields())

        assert specs
        assert all(spec.sensitive for spec in specs)
        assert all(spec.field_info.sensitive for spec in specs)

    def test_public_sibling_and_standalone_class_stay_unmasked(self) -> None:
        class Root(DotEnvConfig):
            env_prefix = "NESTED_SIBLING_"
            public_creds: _NestedCreds = Field(default_factory=_NestedCreds)
            secret_creds: _NestedCreds = Field(default_factory=_NestedCreds, sensitive=True)

        sensitivity = {spec.dotted_name: spec.sensitive for spec in Root.iter_fields()}

        assert sensitivity == {
            "public_creds.token": False,
            "public_creds.labels": False,
            "secret_creds.token": True,
            "secret_creds.labels": True,
        }
        # The shared class declaration itself is untouched by the sensitive mount.
        assert all(spec.sensitive is False for spec in _NestedCreds.iter_fields())
        assert _NestedCreds.get_fields()["token"][1].sensitive is False


def _config_with_payload(annotation: Any, default: Any) -> type[DotEnvConfig]:
    """Build a config class whose single `payload` field holds *default*.

    A dynamically built class keeps the annotation under test exact — a
    parametrized element type cannot be written in a class body. Each case
    supplies its own payload, so the tests do not share mutable state.
    """
    return type(
        "Config",
        (DotEnvConfig,),
        {
            "__annotations__": {"payload": annotation},
            "payload": Field(default_factory=lambda: default),
        },
    )


class TestSensitiveValues:
    """`iter_sensitive_values()` yields the plaintext secrets a config holds."""

    def test_values_inside_a_sensitive_section_are_yielded(self) -> None:
        class Credential(StrEnum):
            PROD = "enum-secret"

        class Creds(DotEnvConfig):
            env_prefix = "NSV_CREDS_"
            token: str = Field()
            labels: list[str] = Field(default_factory=list)
            mode: Credential = Field(default=Credential.PROD)

        class Root(DotEnvConfig):
            env_prefix = "NSV_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        config = Root.load_from_dict(
            {"NSV_CREDS_TOKEN": "token-secret", "NSV_CREDS_LABELS": "first,second"}
        )

        assert list(config.iter_sensitive_values()) == [
            "token-secret",
            "first",
            "second",
            "enum-secret",
        ]

    def test_a_sensitive_section_yields_its_dsn_whole_url_without_credentials(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSV_DSN_CREDS_"
            endpoint: HttpUrl = Field()

        class Root(DotEnvConfig):
            env_prefix = "NSV_DSN_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        config = Root.load_from_dict(
            {"NSV_DSN_CREDS_ENDPOINT": "https://user:p%40ss@hooks.example.com/services/T00/token"}
        )

        assert list(config.iter_sensitive_values(include_dsn_credentials=False)) == [
            "https://user:p%40ss@hooks.example.com/services/T00/token"
        ]

    def test_optional_sensitive_section_values_follow_activation(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSV_OPT_CREDS_"
            token: str = Field(default="optional-secret")

        class Root(DotEnvConfig):
            env_prefix = "NSV_OPT_"
            creds: Creds | None = Field(default=None, sensitive=True)

        assert list(Root.load_from_dict({}).iter_sensitive_values()) == []
        assert list(
            Root.load_from_dict({"NSV_OPT_CREDS_TOKEN": "optional-secret"}).iter_sensitive_values()
        ) == ["optional-secret"]

    def test_a_multi_level_sensitive_section_yields_its_deepest_values(self) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "NSV_DEEP_INNER_"
            token: str = Field(default="deep-secret")

        class Middle(DotEnvConfig):
            inner: Inner = Field(default_factory=Inner)

        class Root(DotEnvConfig):
            middle: Middle = Field(default_factory=Middle, sensitive=True)

        assert list(Root.load_from_dict({}).iter_sensitive_values()) == ["deep-secret"]

    def test_recursive_false_stays_leaf_local(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSV_LOCAL_CREDS_"
            token: str = Field(default="nested-secret")

        class Root(DotEnvConfig):
            top: str = Field(default="top-secret", sensitive=True)
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        assert list(Root.load_from_dict({}).iter_sensitive_values(recursive=False)) == [
            "top-secret"
        ]

    def test_an_extracted_child_yields_its_own_secrets(self) -> None:
        class Inner(DotEnvConfig):
            env_prefix = "NSV_CHILD_INNER_"
            token: str = Field(default="grandchild-secret")

        class Creds(DotEnvConfig):
            env_prefix = "NSV_CHILD_CREDS_"
            token: str = Field(default="child-secret")
            inner: Inner = Field(default_factory=Inner)

        class Root(DotEnvConfig):
            env_prefix = "NSV_CHILD_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        child = Root.load_from_dict({}).creds

        assert list(child.iter_sensitive_values()) == ["child-secret", "grandchild-secret"]
        # A direct child stays leaf-local with recursive=False, exactly like
        # iter_fields(recursive=False) does.
        assert list(child.iter_sensitive_values(recursive=False)) == ["child-secret"]

    def test_a_grafted_child_contributes_its_secrets(self) -> None:
        class Creds(DotEnvConfig):
            env_prefix = "NSV_GRAFT_CREDS_"
            token: str = Field(default="graft-secret")

        class SecretRoot(DotEnvConfig):
            env_prefix = "NSV_GRAFT_SECRET_"
            creds: Creds = Field(default_factory=Creds, sensitive=True)

        class PublicRoot(DotEnvConfig):
            env_prefix = "NSV_GRAFT_PUBLIC_"
            creds: Creds | None = Field(default=None)

        public = PublicRoot.load_from_dict({})
        assert list(public.iter_sensitive_values()) == []

        public.creds = SecretRoot.load_from_dict({}).creds

        assert list(public.iter_sensitive_values()) == ["graft-secret"]
        assert list(public.creds.iter_sensitive_values()) == ["graft-secret"]

    def test_secrets_inside_an_active_optional_section_are_yielded(self) -> None:
        class OptionalSection(DotEnvConfig):
            env_prefix = "APP_OPTIONAL_"
            token: SecretStr = Field()

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            section: OptionalSection | None = Field(default=None)

        config = Root.load_from_dict({"APP_OPTIONAL_TOKEN": "optional-secret"})

        assert list(config.iter_sensitive_values()) == ["optional-secret"]

    def test_an_inactive_optional_section_contributes_no_secrets(self) -> None:
        class OptionalSection(DotEnvConfig):
            env_prefix = "APP_OPTIONAL_"
            token: SecretStr = Field()

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            section: OptionalSection | None = Field(default=None)

        config = Root.load_from_dict({})

        assert config.section is None
        assert list(config.iter_sensitive_values()) == []

    def test_secretstr_and_sensitive_string_are_yielded(self) -> None:
        class Config(DotEnvConfig):
            api_key: SecretStr = Field()
            signing_key: str = Field(sensitive=True)
            public_name: str = Field(default="visible")
            retries: int = Field(default=3, sensitive=True)

        config = Config.load_from_dict({"API_KEY": "secret-token", "SIGNING_KEY": "signing-token"})

        assert list(config.iter_sensitive_values()) == ["secret-token", "signing-token"]

    def test_string_subclass_cannot_substitute_a_masked_rendering(self) -> None:
        class MaskedString(str):
            def __str__(self) -> str:
                return "**********"

        class Config(DotEnvConfig):
            token: str = Field(
                default_factory=lambda: MaskedString("actual-secret"), sensitive=True
            )

        assert list(Config.load_from_dict({}).iter_sensitive_values()) == ["actual-secret"]

    def test_empty_secret_is_skipped_and_whitespace_is_preserved(self) -> None:
        class Config(DotEnvConfig):
            empty: SecretStr = Field(default=SecretStr(""))
            blank: SecretStr = Field(default=SecretStr("   "))
            empty_plain: str = Field(default="", sensitive=True)
            blank_plain: str = Field(default="\t", sensitive=True)
            optional: str | None = Field(default=None, sensitive=True)

        assert list(Config.load_from_dict({}).iter_sensitive_values()) == ["   ", "\t"]

    def test_values_are_deduplicated_in_first_seen_order(self) -> None:
        class Config(DotEnvConfig):
            primary: SecretStr = Field()
            replica: SecretStr = Field()

        config = Config.load_from_dict({"PRIMARY": "same-secret", "REPLICA": "same-secret"})

        assert list(config.iter_sensitive_values()) == ["same-secret"]

    def test_case_different_values_are_kept_apart(self) -> None:
        class Config(DotEnvConfig):
            lower: SecretStr = Field(default=SecretStr("secret"))
            upper: SecretStr = Field(default=SecretStr("SECRET"))

        assert list(Config.load_from_dict({}).iter_sensitive_values()) == ["secret", "SECRET"]

    def test_enum_member_values_are_unwrapped(self) -> None:
        class Credential(Enum):
            PROD = SecretStr("enum-secret")

        class Environment(StrEnum):
            PROD = "environment-secret"

        class Config(DotEnvConfig):
            credential: Credential = Field(default=Credential.PROD)
            environment: Environment = Field(default=Environment.PROD, sensitive=True)

        assert list(Config.load_from_dict({}).iter_sensitive_values()) == [
            "enum-secret",
            "environment-secret",
        ]

    @pytest.mark.parametrize(
        ("annotation", "default", "expected"),
        [
            pytest.param(list[SecretStr], ["list-secret"], ["list-secret"], id="list"),
            pytest.param(set[SecretStr], {"set-secret"}, ["set-secret"], id="set"),
            pytest.param(
                frozenset[SecretStr],
                frozenset({"frozen-secret"}),
                ["frozen-secret"],
                id="frozenset",
            ),
            pytest.param(
                tuple[SecretStr, ...],
                ("tuple-secret", "second-secret"),
                ["tuple-secret", "second-secret"],
                id="variadic-tuple",
            ),
            pytest.param(
                tuple[str, SecretStr],
                ("visible", "positional-secret"),
                ["positional-secret"],
                id="fixed-tuple",
            ),
            pytest.param(
                list[list[SecretStr]], [["nested-secret"]], ["nested-secret"], id="nested-list"
            ),
            pytest.param(
                list[SecretStr] | None,
                ["optional-secret"],
                ["optional-secret"],
                id="optional-list",
            ),
            pytest.param(
                Annotated[list[SecretStr], "metadata"],
                ["annotated-secret"],
                ["annotated-secret"],
                id="annotated-list",
            ),
            pytest.param(
                _SecretTupleAlias,
                ("visible", ["aliased-secret"]),
                ["aliased-secret"],
                id="pep695-aliased-container",
            ),
            pytest.param(
                dict[str, SecretStr],
                {"visible_key": "dict-value-secret"},
                ["dict-value-secret"],
                id="mapping-values",
            ),
            pytest.param(
                dict[SecretStr, str],
                {SecretStr("dict-key-secret"): "visible"},
                ["dict-key-secret"],
                id="mapping-secret-keys",
            ),
            pytest.param(list[str], ["not-a-secret"], [], id="plain-list-ignored"),
            pytest.param(dict[str, str], {"key": "not-a-secret"}, [], id="plain-dict-ignored"),
        ],
    )
    def test_typed_collections_are_walked_by_their_element_types(
        self, annotation: Any, default: Any, expected: list[str]
    ) -> None:
        config = _config_with_payload(annotation, default).load_from_dict({})

        assert list(config.iter_sensitive_values()) == expected

    def test_secret_key_annotation_covers_a_plain_runtime_string(self) -> None:
        config = _config_with_payload(
            dict[SecretStr, str], {"plain-runtime-key": "visible"}
        ).load_from_dict({})

        assert list(config.iter_sensitive_values()) == ["plain-runtime-key"]

    def test_runtime_secret_mapping_keys_do_not_depend_on_key_annotation(self) -> None:
        dsn_key = HttpUrl("https://user:p%40ss@example.com/path")
        config = _config_with_payload(
            dict[object, object],
            {SecretStr("runtime-key-secret"): "visible", dsn_key: "also-visible"},
        ).load_from_dict({})

        assert list(config.iter_sensitive_values()) == [
            "runtime-key-secret",
            "p%40ss",
            "p@ss",
        ]

    def test_sensitive_collections_yield_their_strings_without_key_names(self) -> None:
        class Config(DotEnvConfig):
            names: list[str] = Field(default_factory=lambda: ["first", "second"], sensitive=True)
            tagged: dict[str, str] = Field(
                default_factory=lambda: {"ordinary_key": "value-secret"}, sensitive=True
            )
            optional: list[str | None] = Field(
                default_factory=lambda: ["present-secret", None], sensitive=True
            )

        assert list(Config.load_from_dict({}).iter_sensitive_values()) == [
            "first",
            "second",
            "value-secret",
            "present-secret",
        ]

    def test_json_payload_needs_the_sensitive_flag_and_never_yields_key_names(self) -> None:
        class Sensitive(DotEnvConfig):
            payload: Json[dict[str, str]] = Field(sensitive=True)

        class Plain(DotEnvConfig):
            payload: Json[dict[str, str]] = Field()

        values = {"PAYLOAD": '{"host": "db.internal", "token": "json-secret"}'}

        assert list(Sensitive.load_from_dict(values).iter_sensitive_values()) == [
            "db.internal",
            "json-secret",
        ]
        assert list(Plain.load_from_dict(values).iter_sensitive_values()) == []

    def test_non_string_scalars_are_skipped_even_when_sensitive(self) -> None:
        class Config(DotEnvConfig):
            retries: int = Field(default=3, sensitive=True)
            ratio: float = Field(default=1.5, sensitive=True)
            enabled: bool = Field(default=True, sensitive=True)
            raw: bytes = Field(default=b"raw-secret", sensitive=True)
            path: Path = Field(default=Path("/tmp/secret-path"), sensitive=True)
            identifier: UUID = Field(
                default=UUID("12345678-1234-5678-1234-567812345678"), sensitive=True
            )
            timestamp: datetime = Field(default=datetime(2026, 1, 1, tzinfo=UTC), sensitive=True)

        assert list(Config.load_from_dict({}).iter_sensitive_values()) == []

    def test_non_string_scalar_is_never_stringified(self) -> None:
        class NoStringConversion:
            def __str__(self) -> str:
                raise AssertionError("a non-string scalar must not be stringified")

        class Config(DotEnvConfig):
            opaque: object = Field(default_factory=NoStringConversion, sensitive=True)

        assert list(Config.load_from_dict({}).iter_sensitive_values()) == []

    def test_dsn_yields_only_raw_and_decoded_password(self) -> None:
        class Config(DotEnvConfig):
            dsn: PostgresDsn = Field()

        config = Config.load_from_dict(
            {"DSN": "postgresql://user%40x:p%40ss@localhost:5432/my%20db"}
        )

        assert list(config.iter_sensitive_values()) == ["p%40ss", "p@ss"]

    @pytest.mark.parametrize(
        ("field_type", "url", "expected"),
        [
            pytest.param(
                HttpUrl,
                "https://storage.example.com/blob?sig=sas-secret&mode=read",
                ["sas-secret"],
                id="httpurl-query-sig",
            ),
            pytest.param(
                PostgresDsn,
                "postgresql://host/db?password=query-secret&sslmode=require",
                ["query-secret"],
                id="postgres-query-password",
            ),
            pytest.param(
                HttpUrl,
                "https://api.example.com/v1;token=param-secret;version=2",
                ["param-secret"],
                id="httpurl-semicolon-params",
            ),
            pytest.param(
                HttpUrl,
                "https://api.example.com/v1?db=0;password=subpair-secret&mode=ro",
                ["subpair-secret"],
                id="httpurl-semicolon-subpair-in-query",
            ),
            pytest.param(
                HttpUrl,
                "https://api.example.com/callback#access_token=frag-secret&state=ok",
                ["frag-secret"],
                id="httpurl-fragment-token",
            ),
            pytest.param(
                HttpUrl,
                "https://storage.example.com/blob?sig=abc%2Bdef%3D&mode=read",
                ["abc%2Bdef%3D", "abc+def="],
                id="httpurl-percent-encoded-query",
            ),
            pytest.param(
                HttpUrl,
                "https://user:u%2Bpw@api.example.com/v1;token=p%2Bsec?sig=q%2Bsec#access_token=f%2Bsec",
                ["u%2Bpw", "u+pw", "p%2Bsec", "p+sec", "q%2Bsec", "q+sec", "f%2Bsec", "f+sec"],
                id="httpurl-all-credential-components",
            ),
        ],
    )
    def test_dsn_yields_sensitive_query_params_and_fragment_credentials_without_whole_url(
        self,
        field_type: type[BaseDsn],
        url: str,
        expected: list[str],
    ) -> None:
        config_cls = type(
            "Config",
            (DotEnvConfig,),
            {"__annotations__": {"endpoint": field_type}, "endpoint": Field()},
        )
        config = config_cls.load_from_dict({"ENDPOINT": url})

        extracted = list(config.iter_sensitive_values())

        assert extracted == expected
        assert url not in extracted

    def test_sensitive_dsn_yields_the_whole_url_before_its_passwords(self) -> None:
        class Config(DotEnvConfig):
            webhook: HttpUrl = Field(sensitive=True)

        config = Config.load_from_dict({"WEBHOOK": "https://user:p%40ss@example.com/path"})

        assert list(config.iter_sensitive_values()) == [
            "https://user:p%40ss@example.com/path",
            "p%40ss",
            "p@ss",
        ]

    def test_sensitive_dsn_without_userinfo_still_yields_the_whole_url(self) -> None:
        class Config(DotEnvConfig):
            webhook: HttpUrl = Field(sensitive=True)

        config = Config.load_from_dict(
            {"WEBHOOK": "https://hooks.example.com/services/T00/B00/token"}
        )

        assert list(config.iter_sensitive_values()) == [
            "https://hooks.example.com/services/T00/B00/token"
        ]

    def test_dsn_without_a_password_yields_nothing(self) -> None:
        class Config(DotEnvConfig):
            dsn: RedisDsn = Field()

        assert (
            list(Config.load_from_dict({"DSN": "redis://cache:6379/0"}).iter_sensitive_values())
            == []
        )

    def test_dsn_with_explicit_empty_password_yields_nothing(self) -> None:
        # An explicitly empty password (``user:@host``) is not a secret: it must
        # not enter the sensitive-value chain as "" either.
        class Config(DotEnvConfig):
            dsn: PostgresDsn = Field()

        config = Config.load_from_dict({"DSN": "postgresql://user:@localhost:5432/app"})

        assert list(config.iter_sensitive_values()) == []

    def test_sqlalchemy_postgres_dsn_yields_raw_and_decoded_password(self) -> None:
        class Config(DotEnvConfig):
            single: PostgresDsn = Field()
            multi: PostgresDsn = Field()

        config = Config.load_from_dict(
            {
                "SINGLE": "postgresql+asyncpg://user:p%40ss@localhost:5432/app",
                "MULTI": "postgresql+psycopg://user:s%23cret@primary:5432,replica:5433/app",
            }
        )

        assert list(config.iter_sensitive_values()) == [
            "p%40ss",
            "p@ss",
            "s%23cret",
            "s#cret",
        ]

    def test_custom_base_dsn_subclass_follows_dsn_sensitivity_rules(self) -> None:
        class AmqpDsn(BaseDsn):
            allowed_schemes = ("amqp", "amqps")

        class Config(DotEnvConfig):
            broker: AmqpDsn = Field()
            secret_broker: AmqpDsn = Field(sensitive=True)

        specs = {spec.field_name: spec for spec in Config.iter_fields()}
        assert specs["broker"].sensitive is True
        assert specs["secret_broker"].sensitive is True

        config = Config.load_from_dict(
            {
                "BROKER": "amqps://user:p%40ss@broker.example.com/vhost",
                "SECRET_BROKER": "amqps://user:top%21secret@broker.example.com/token-path",
            }
        )

        assert list(config.iter_sensitive_values()) == [
            "p%40ss",
            "p@ss",
            "amqps://user:top%21secret@broker.example.com/token-path",
            "top%21secret",
            "top!secret",
        ]

    @pytest.mark.parametrize(
        ("bad_value", "type_name"),
        [
            pytest.param("false", "str", id="string"),
            pytest.param(0, "int", id="zero"),
            pytest.param(1, "int", id="one"),
            pytest.param(None, "NoneType", id="none"),
        ],
    )
    def test_non_bool_include_dsn_credentials_raises_eagerly(
        self, bad_value: object, type_name: str
    ) -> None:
        class Config(DotEnvConfig):
            dsn: PostgresDsn = Field(default="postgresql://user:pw@localhost/db")

        config = Config.load_from_dict({})

        # A call, not a `next()`, must raise: the outer method validates
        # before the generator is ever created.
        with pytest.raises(
            TypeError,
            match=rf"^include_dsn_credentials must be bool, got {type_name}$",
        ):
            config.iter_sensitive_values(include_dsn_credentials=bad_value)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Deliberately bad argument.

    def test_invalid_include_dsn_credentials_is_rejected_before_schema_traversal(self) -> None:
        config = _IndirectCycleRoot()

        with pytest.raises(TypeError, match="include_dsn_credentials must be bool, got str"):
            config.iter_sensitive_values(include_dsn_credentials="false")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Deliberately bad argument.

    def test_invalid_include_dsn_credentials_error_does_not_echo_the_value(self) -> None:
        class Config(DotEnvConfig):
            dsn: PostgresDsn = Field(default="postgresql://user:pw@localhost/db")

        config = Config.load_from_dict({})

        with pytest.raises(TypeError) as raised:
            config.iter_sensitive_values(include_dsn_credentials="s3cred-echo-value")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Deliberately bad argument.

        message = str(raised.value)
        assert message.endswith("got str")
        assert "s3cred-echo-value" not in message

    def test_include_dsn_credentials_false_suppresses_every_plain_dsn_branch(self) -> None:
        class AmqpDsn(BaseDsn):
            allowed_schemes = ("amqp", "amqps")

        class Broker(Enum):
            PROD = AmqpDsn("amqps://user:enum-pw@broker.example.com/vhost")

        class Credential(Enum):
            PROD = SecretStr("enum-secretstr-unchanged")

        class Section(DotEnvConfig):
            broker: AmqpDsn = Field(default="amqps://user:section-pw@broker.example.com/vhost")

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            scalar: PostgresDsn = Field(default="postgresql://user:scalar-pw@localhost/db")
            optional: HttpUrl | None = Field(default="https://user:optional-pw@example.com")
            member: Broker = Field(default=Broker.PROD)
            sequence: list[HttpUrl] = Field(
                default_factory=lambda: [HttpUrl("https://user:list-pw@example.com")]
            )
            tuple_values: tuple[HttpUrl, ...] = Field(
                default_factory=lambda: (HttpUrl("https://user:tuple-pw@example.com"),)
            )
            set_values: set[HttpUrl] = Field(
                default_factory=lambda: {HttpUrl("https://user:set-pw@example.com")}
            )
            frozenset_values: frozenset[HttpUrl] = Field(
                default_factory=lambda: frozenset(
                    {HttpUrl("https://user:frozenset-pw@example.com")}
                )
            )
            values: dict[str, HttpUrl] = Field(
                default_factory=lambda: {"u": HttpUrl("https://user:dict-value-pw@example.com")}
            )
            keys: dict[HttpUrl, str] = Field(
                default_factory=lambda: {HttpUrl("https://user:dict-key-pw@example.com"): "v"}
            )
            broker: AmqpDsn = Field(default="amqps://user:subclass-pw@broker.example.com/vhost")
            section: Section = Field(default_factory=Section)
            api_key: SecretStr = Field(default=SecretStr("secretstr-unchanged"))
            signing_key: str = Field(default="plain-sensitive-unchanged", sensitive=True)
            credential: Credential = Field(default=Credential.PROD)
            sensitive_items: list[str] = Field(
                default_factory=lambda: ["sensitive-list-unchanged"], sensitive=True
            )
            payload: Json[dict[str, str]] = Field(
                default={"token": "json-sensitive-unchanged"}, sensitive=True
            )

        config = Config.load_from_dict({})

        assert list(config.iter_sensitive_values(include_dsn_credentials=False)) == [
            "secretstr-unchanged",
            "plain-sensitive-unchanged",
            "enum-secretstr-unchanged",
            "sensitive-list-unchanged",
            "json-sensitive-unchanged",
        ]

    def test_flag_off_does_not_reparse_plain_or_sensitive_dsns(self) -> None:
        class CustomDsn(BaseDsn):
            allowed_schemes = ("custom",)

            @property
            def parsed(self) -> ParseResult:
                raise AssertionError("DSN parsing must be skipped when credentials are excluded")

        class Config(DotEnvConfig):
            plain: CustomDsn = Field(default="custom://user:plain-pw@example.com/db")
            sensitive: CustomDsn = Field(
                default="custom://user:sensitive-pw@example.com/token", sensitive=True
            )

        config = Config.load_from_dict({})

        assert list(config.iter_sensitive_values(include_dsn_credentials=False)) == [
            "custom://user:sensitive-pw@example.com/token"
        ]

    def test_sensitive_dsn_with_flag_off_yields_only_the_whole_url(self) -> None:
        class Config(DotEnvConfig):
            webhook: HttpUrl = Field(sensitive=True)

        config = Config.load_from_dict(
            {
                "WEBHOOK": (
                    "https://user:p%40ss@example.com/v1;token=param-secret"
                    "?password=query-secret#access_token=frag-secret"
                )
            }
        )

        assert list(config.iter_sensitive_values(include_dsn_credentials=False)) == [
            "https://user:p%40ss@example.com/v1;token=param-secret"
            "?password=query-secret#access_token=frag-secret"
        ]

    def test_sensitive_mapping_never_promotes_dsn_keys_even_with_flag_off(self) -> None:
        class Config(DotEnvConfig):
            endpoints: dict[object, object] = Field(
                default_factory=lambda: {
                    HttpUrl("https://user:key-pw@example.com"): "visible-value"
                },
                sensitive=True,
            )

        config = Config.load_from_dict({})

        # Mapping keys walk with `in_sensitive_field=False`, so a `sensitive=True`
        # mapping must not turn a DSN key into a whole-URL secret; with the flag
        # off its credentials are suppressed too. The mapping's plain-string
        # value is still secret material.
        assert list(config.iter_sensitive_values(include_dsn_credentials=False)) == [
            "visible-value"
        ]
        assert list(config.iter_sensitive_values()) == [
            "key-pw",
            "visible-value",
        ]

    def test_include_dsn_credentials_true_matches_the_default_walk(self) -> None:
        class Config(DotEnvConfig):
            dsn: PostgresDsn = Field(default="postgresql://user:p%40ss@localhost:5432/app")
            webhook: HttpUrl = Field(sensitive=True)
            api_key: SecretStr = Field(default=SecretStr("sk-secret"))

        config = Config.load_from_dict({"WEBHOOK": "https://user:p%40ss@example.com/path"})

        explicit = list(config.iter_sensitive_values(include_dsn_credentials=True))

        assert explicit == list(config.iter_sensitive_values())
        assert explicit == [
            "p%40ss",
            "p@ss",
            "https://user:p%40ss@example.com/path",
            "sk-secret",
        ]

    def test_nested_section_dsn_follows_both_flags(self) -> None:
        class Section(DotEnvConfig):
            dsn: PostgresDsn = Field(default="postgresql://user:section-pw@localhost/db")
            token: SecretStr = Field(default=SecretStr("section-secret"))

        class Config(DotEnvConfig):
            own: SecretStr = Field(default=SecretStr("own-secret"))
            section: Section = Field(default_factory=Section)

        config = Config.load_from_dict({})

        assert list(config.iter_sensitive_values()) == [
            "own-secret",
            "section-pw",
            "section-secret",
        ]
        assert list(config.iter_sensitive_values(include_dsn_credentials=False)) == [
            "own-secret",
            "section-secret",
        ]
        assert list(
            config.iter_sensitive_values(recursive=False, include_dsn_credentials=False)
        ) == ["own-secret"]

    def test_nested_section_values_follow_the_recursive_flag(self) -> None:
        class Section(DotEnvConfig):
            token: SecretStr = Field(default=SecretStr("section-secret"))

        class Config(DotEnvConfig):
            own: SecretStr = Field(default=SecretStr("own-secret"))
            section: Section = Field(default_factory=Section)

        config = Config.load_from_dict({})

        assert list(config.iter_sensitive_values()) == ["own-secret", "section-secret"]
        assert list(config.iter_sensitive_values(recursive=False)) == ["own-secret"]

    def test_only_declared_fields_are_inspected(self) -> None:
        class Config(DotEnvConfig):
            token: SecretStr = Field(default=SecretStr("declared-secret"))

        config = Config.load_from_dict({})
        # A non-field attribute, as `post_load()` may compute: the walk is
        # schema-driven, so it never guesses at extra instance state.
        extra: Any = config
        extra.derived_token = SecretStr("extra-secret")

        assert list(config.iter_sensitive_values()) == ["declared-secret"]

    def test_bare_and_partially_populated_instances_are_safe(self) -> None:
        class Section(DotEnvConfig):
            token: SecretStr = Field(default=SecretStr("section-secret"))

        class Config(DotEnvConfig):
            first: SecretStr = Field(default=SecretStr("first-secret"))
            second: SecretStr = Field(default=SecretStr("second-secret"))
            section: Section = Field(default_factory=Section)

        assert list(Config().iter_sensitive_values()) == []

        config = Config.load_from_dict({})
        config.section = None  # type: ignore[assignment]  # ty: ignore[invalid-assignment]  # A section that load() never populated.
        del config.first

        assert list(config.iter_sensitive_values()) == ["second-secret"]

    def test_self_referential_containers_terminate(self) -> None:
        class Config(DotEnvConfig):
            values: list[str] = Field(default_factory=list, sensitive=True)
            payload: dict[str, str] = Field(default_factory=dict, sensitive=True)

        config = Config.load_from_dict({})
        # Deliberately self-referential containers, built through `Any` so the
        # deliberate cycle is not a type error in the test itself.
        values: Any = config.values
        values.extend(["list-secret", values])
        payload: Any = config.payload
        payload["key"] = "dict-secret"
        payload["self"] = payload

        assert list(config.iter_sensitive_values()) == ["list-secret", "dict-secret"]

    def test_shared_container_is_inspected_under_each_annotation(self) -> None:
        shared = ["shared-secret"]

        class Config(DotEnvConfig):
            # One list reached twice in a single value: the first annotation
            # cannot see a secret, the second can. The cycle guard must forget
            # the container once the first branch is done with it.
            pair: tuple[list[str], list[SecretStr]] = Field(
                default_factory=lambda: (shared, shared)
            )

        config = Config.load_from_dict({})

        assert config.pair[0] is config.pair[1]
        assert list(config.iter_sensitive_values()) == ["shared-secret"]

    def test_cyclic_config_schema_raises(self) -> None:
        with pytest.raises(ValueError, match=r"cyclic nested configuration"):
            list(_IndirectCycleRoot().iter_sensitive_values())

    def test_extraction_logs_nothing(self, caplog: pytest.LogCaptureFixture) -> None:
        class Config(DotEnvConfig):
            token: SecretStr = Field(default=SecretStr("never-logged-secret"))

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            secrets = list(Config.load_from_dict({}).iter_sensitive_values())

        assert secrets == ["never-logged-secret"]
        assert caplog.records == []
        assert "never-logged-secret" not in caplog.text


class TestNonBoolIntrospectionOptions:
    """Introspection methods reject a non-bool recursive flag eagerly."""

    @pytest.mark.parametrize(
        "invalid",
        ["false", 0, None, ["hunter2"]],
        ids=["str", "int", "none", "list"],
    )
    @pytest.mark.parametrize("call_name", ["iter_fields", "env_var_names", "env_prefixes"])
    def test_recursive_must_be_bool_at_call_time(self, call_name: str, invalid: Any) -> None:
        method = getattr(_Outer, call_name)

        with pytest.raises(TypeError) as exc_info:
            method(recursive=invalid)

        message = str(exc_info.value)
        assert "recursive must be a bool" in message
        assert type(invalid).__name__ in message
        assert "hunter2" not in message

    @pytest.mark.parametrize(
        "invalid",
        ["false", 0, None, ["hunter2"]],
        ids=["str", "int", "none", "list"],
    )
    def test_iter_sensitive_values_rejects_non_bool_recursive_eagerly(self, invalid: Any) -> None:
        config = _Outer.load_from_dict({})

        with pytest.raises(TypeError) as exc_info:
            config.iter_sensitive_values(recursive=invalid)

        message = str(exc_info.value)
        assert "recursive must be a bool" in message
        assert type(invalid).__name__ in message
        assert "hunter2" not in message
