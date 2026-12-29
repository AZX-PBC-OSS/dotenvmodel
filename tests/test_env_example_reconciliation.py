"""Shared environment-variable reconciliation in ``generate_env_example()``.

Declarations sharing a primary environment variable across multiple config
roots or within one flattened config reconcile into one entry with the safest
sensitivity and requiredness, retain first-occurrence position/prose/examples,
record ownership and fallback-alias coupling notes, and fail closed with a
names-only ``ValueError`` before any file write when incompatible.
"""

import collections.abc
import logging
import re
import typing
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal

import pytest

from dotenvmodel import (
    DotEnvConfig,
    Field,
    TypeAliasResolutionError,
    field_validator,
    generate_env_example,
)
from dotenvmodel.types import Json, PostgresDsn, RedisDsn, SecretStr
from tests.conftest import generated_value, write_generated_env_file

type _TagListAlias = list[str]
type _OptionalTagListAlias = typing.Optional[typing.List[str]]  # noqa: UP006, UP045  # intentionally tests legacy Optional/List alias
type _RecursiveJsonValue = str | list[_RecursiveJsonValue]


class _Color(Enum):
    RED = "red"
    GREEN = "green"


class _SharedConnection(DotEnvConfig):
    """Nested section reused by two roots; its own prefix is absolute."""

    env_prefix = "DB_"
    dsn: str = Field(default="postgresql://localhost/app", description="Database DSN")


class _ApiRoot(DotEnvConfig):
    env_prefix = "API_"
    port: int = Field(default=8000, description="API port")
    database: _SharedConnection = Field(default_factory=_SharedConnection)


class _WorkerRoot(DotEnvConfig):
    env_prefix = "WORKER_"
    concurrency: int = Field(default=4, description="Worker concurrency")
    database: _SharedConnection = Field(default_factory=_SharedConnection)


class _WorkerOnlySharedRoot(DotEnvConfig):
    env_prefix = "WORKER_"
    database: _SharedConnection = Field(default_factory=_SharedConnection)


class _ServiceDatabase(DotEnvConfig):
    env_prefix = "SVC_"
    database_url: PostgresDsn = Field(
        alias="DATABASE_URL",
        description="Service database",
        example="postgresql://svc@db.internal/app",
    )


class _HealthDatabase(DotEnvConfig):
    env_prefix = "HEALTH_"
    database_url: PostgresDsn | None = Field(
        alias="DATABASE_URL",
        default=None,
        description="Health probe database",
        example="postgresql://health@db.internal/app",
    )


class _PlainToken(DotEnvConfig):
    env_prefix = "APP_"
    token: str = Field(alias="SHARED_TOKEN", default="plain-default")


class _SensitiveToken(DotEnvConfig):
    env_prefix = "APP_"
    token: str = Field(alias="SHARED_TOKEN", default="secret-default", sensitive=True)


class _ApiSection(DotEnvConfig):
    env_prefix = "API_"
    region: str = Field(default="us")
    token: str = Field(alias="SHARED_TOKEN", default="t")


class _WorkerSection(DotEnvConfig):
    env_prefix = "WORKER_"
    token: str = Field(alias="SHARED_TOKEN", default="t")


class _DatabaseSection(DotEnvConfig):
    env_prefix = "DB_"
    url: str = Field(alias=["DB_URL", "SHARED_TOKEN"], default="postgresql://localhost/db")


class _ApiSectionRoot(DotEnvConfig):
    api: _ApiSection = Field(default_factory=_ApiSection)


class _WorkerSectionRoot(DotEnvConfig):
    worker: _WorkerSection = Field(default_factory=_WorkerSection)


class _DatabaseSectionRoot(DotEnvConfig):
    db: _DatabaseSection = Field(default_factory=_DatabaseSection)


def _make_module_level_config(
    module: str,
    name: str,
    *,
    field_type: object = str,
    field_info: Any,
) -> type[DotEnvConfig]:
    """Build a top-level-shaped DotEnvConfig class with controlled ``__module__``."""
    namespace: dict[str, Any] = {
        "__module__": module,
        "__qualname__": name,
        "__annotations__": {"shared": field_type},
        "shared": field_info,
    }
    return type(name, (DotEnvConfig,), namespace)


def _make_single_field_config(name: str, field_type: object, field_info: Any) -> type[DotEnvConfig]:
    """Build a concrete DotEnvConfig subclass with one annotated field."""
    namespace: dict[str, Any] = {
        "__annotations__": {"value": field_type},
        "value": field_info,
    }
    return type(name, (DotEnvConfig,), namespace)


class TestSharedVariableReconciliation:
    """A primary env var declared in several places renders exactly once.

    Declarations are grouped by their exact primary env var across roots and
    inside one flattened config. Compatible ones collapse into a single entry
    with the safest sensitivity and requiredness, incompatible ones fail closed
    before anything is written, and the retained entry carries names-only
    ownership and fallback-coupling notes.
    """

    def test_identical_roots_render_one_block(self) -> None:
        assert generate_env_example(
            [_SharedConnection, _SharedConnection], line_ending="\n"
        ) == generate_env_example(_SharedConnection, line_ending="\n")

    def test_shared_nested_section_renders_its_variable_once(self) -> None:
        output = generate_env_example([_ApiRoot, _WorkerRoot], line_ending="\n")

        assert generated_value(output, "DB_DSN") == '"postgresql://localhost/app"'
        # Both roots keep their own block and variables.
        assert "# Configuration for _ApiRoot" in output
        assert "# Configuration for _WorkerRoot" in output
        assert generated_value(output, "API_PORT") == "8000"
        assert generated_value(output, "WORKER_CONCURRENCY") == "4"
        # The retained entry names the other root that reaches the shared
        # section, which its own block does not show.
        assert "# Also used by: _WorkerRoot" in output

    def test_a_root_and_the_section_it_nests_render_the_variable_once(self) -> None:
        output = generate_env_example([_ApiRoot, _SharedConnection], line_ending="\n")

        assert generated_value(output, "DB_DSN") == '"postgresql://localhost/app"'
        assert "# Configuration for _SharedConnection" not in output
        # The standalone section is a second declaration of the same variable.
        assert "# Also used by: _SharedConnection" in output

    def test_same_nested_section_mounted_twice_renders_once_without_self_note(self) -> None:
        class Shared(DotEnvConfig):
            env_prefix = "SHARED_"
            host: str = Field(default="localhost")

        class Root(DotEnvConfig):
            left: Shared = Field(default_factory=Shared)
            right: Shared = Field(default_factory=Shared)

        output = generate_env_example(Root, line_ending="\n")

        assert generated_value(output, "SHARED_HOST") == '"localhost"'
        assert "Also used by" not in output

    def test_shared_nested_section_invokes_a_default_factory_once(self) -> None:
        calls: list[str] = []

        def next_value() -> str:
            calls.append("called")
            return f"value-{len(calls)}"

        class Shared(DotEnvConfig):
            env_prefix = "SHARED_"
            token: str = Field(default_factory=next_value)

        class First(DotEnvConfig):
            shared: Shared = Field(default_factory=Shared)

        class Second(DotEnvConfig):
            shared: Shared = Field(default_factory=Shared)

        output = generate_env_example([First, Second], line_ending="\n")

        assert calls == ["called"]
        assert generated_value(output, "SHARED_TOKEN") == '"value-1"'

    def test_inherited_default_factory_invokes_once_across_subclasses(self) -> None:
        calls: list[str] = []

        def next_value() -> str:
            calls.append("called")
            return f"value-{len(calls)}"

        class Base(DotEnvConfig):
            env_prefix = "SHARED_"
            token: str = Field(default_factory=next_value)

        class AppA(Base):
            port: int = Field(default=8000)

        class AppB(Base):
            workers: int = Field(default=4)

        output = generate_env_example([AppA, AppB], line_ending="\n")

        assert calls == ["called"]
        assert generated_value(output, "SHARED_TOKEN") == '"value-1"'
        assert "# Also used by: AppB" in output

    def test_overridden_inherited_default_factory_stays_independent(self) -> None:
        calls: list[str] = []

        def next_value() -> str:
            calls.append("called")
            return f"value-{len(calls)}"

        class Base(DotEnvConfig):
            env_prefix = "SHARED_"
            token: str = Field(default_factory=next_value)

        class InheritingApp(Base):
            pass

        class OverridingApp(Base):
            token: str = Field(default_factory=next_value)

        with pytest.raises(
            ValueError,
            match=r"SHARED_TOKEN: InheritingApp and OverridingApp differ in default",
        ):
            generate_env_example([InheritingApp, OverridingApp], line_ending="\n")

        assert len(calls) == 2

    def test_duplicate_primary_vars_within_one_config_are_merged(self) -> None:
        class Primary(DotEnvConfig):
            url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/app")

        class Replica(DotEnvConfig):
            url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/app")

        class App(DotEnvConfig):
            primary: Primary = Field(default_factory=Primary)
            replica: Replica = Field(default_factory=Replica)

        output = generate_env_example(App, line_ending="\n")

        assert generated_value(output, "DATABASE_URL") == '"postgresql://localhost/app"'
        assert "# Also used by: Replica" in output
        # describe() stays lossless where the template merges.
        documented = App.describe(output_format="dotenv", line_ending="\n")
        assert documented.count("# DATABASE_URL=") == 2

    def test_distinct_compatible_fields_in_one_class_note_second_field(self) -> None:
        class AppConfig(DotEnvConfig):
            database_url: str = Field(
                default="postgresql://localhost/main",
                description="Primary database",
            )
            replica_url: str = Field(
                alias="DATABASE_URL",
                default="postgresql://localhost/main",
                description="Replica database",
            )

        output = generate_env_example(AppConfig, line_ending="\n")

        assert generated_value(output, "DATABASE_URL") == '"postgresql://localhost/main"'
        assert "# Primary database\n" in output
        assert "# Replica database" not in output
        assert "# Also used by: AppConfig.replica_url\n" in output

    def test_distinct_required_field_in_one_class_notes_promoted_field(self) -> None:
        class AppConfig(DotEnvConfig):
            database_url: str = Field(
                default="postgresql://localhost/main",
                description="Primary database",
            )
            replica_url: str = Field(alias="DATABASE_URL")

        output = generate_env_example(AppConfig, line_ending="\n")

        assert output.count("\nDATABASE_URL=\n") == 1
        assert "# DATABASE_URL=" not in output
        assert "# Primary database\n" in output
        assert "# Also used by: AppConfig.replica_url (required)\n" in output

    def test_distinct_fields_in_repeated_nested_section_deduplicate_field_note(self) -> None:
        class Shared(DotEnvConfig):
            database_url: str = Field(
                default="postgresql://localhost/main",
                description="Primary database",
            )
            replica_url: str = Field(alias="DATABASE_URL")

        class Root(DotEnvConfig):
            left: Shared = Field(default_factory=Shared)
            right: Shared = Field(default_factory=Shared)

        output = generate_env_example(Root, line_ending="\n")

        assert output.count("\nDATABASE_URL=\n") == 1
        assert "# Also used by: Shared.replica_url (required)\n" in output
        assert "Shared.database_url" not in output

    def test_a_block_emptied_by_deduplication_disappears(self) -> None:
        output = generate_env_example([_ApiRoot, _WorkerOnlySharedRoot], line_ending="\n")

        assert generated_value(output, "DB_DSN") == '"postgresql://localhost/app"'
        assert "# Configuration for _WorkerOnlySharedRoot" not in output
        # The pruned root survives as the retained entry's ownership note, so a
        # reader still learns which config uses the variable.
        assert "# Also used by: _WorkerOnlySharedRoot" in output
        assert "\n\n\n" not in output
        assert output.endswith("\n")
        assert not output.endswith("\n\n")

    def test_ownership_note_names_the_root_whose_block_was_pruned(self) -> None:
        class ApiPool(DotEnvConfig):
            env_prefix = "API_"
            size: int = Field(alias="SHARED_POOL", default=5)

        class WorkerPool(DotEnvConfig):
            env_prefix = "WORKER_"
            size: int = Field(alias="SHARED_POOL", default=5)

        class Api(DotEnvConfig):
            pool: ApiPool = Field(default_factory=ApiPool)

        class Worker(DotEnvConfig):
            pool: WorkerPool = Field(default_factory=WorkerPool)

        output = generate_env_example([Api, Worker], line_ending="\n")

        assert generated_value(output, "SHARED_POOL") == "5"
        assert "# Configuration for Worker" not in output
        # The note names the pruned root rather than a section class the file
        # itself never shows.
        assert "# Also used by: Worker" in output
        assert "WorkerPool" not in output

    @pytest.mark.parametrize("required_first_in_other", [True, False], ids=["req-opt", "opt-req"])
    def test_mixed_requiredness_in_one_other_root_lists_that_root_once(
        self, required_first_in_other: bool
    ) -> None:
        class OptionalSection(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE", default="fallback")

        class RequiredSection(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE")

        class RootA(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE", default="fallback")

        def build_root_b() -> type[DotEnvConfig]:
            if required_first_in_other:

                class RootB(DotEnvConfig):
                    first: RequiredSection = Field(default_factory=RequiredSection)
                    second: OptionalSection = Field(default_factory=OptionalSection)

                return RootB

            class RootBOptFirst(DotEnvConfig):
                first: OptionalSection = Field(default_factory=OptionalSection)
                second: RequiredSection = Field(default_factory=RequiredSection)

            RootBOptFirst.__name__ = "RootB"
            RootBOptFirst.__qualname__ = "RootB"
            return RootBOptFirst

        output = generate_env_example([RootA, build_root_b()], line_ending="\n")

        assert output.count("\nSHARED_VALUE=\n") == 1
        assert "# Also used by: RootB (required)\n" in output
        assert "RootB (required), RootB" not in output
        assert "RootB, RootB (required)" not in output

    @pytest.mark.parametrize(
        (
            "configs",
            "note",
            "retained_description",
            "discarded_description",
            "retained_example",
            "discarded_example",
        ),
        [
            (
                [_ServiceDatabase, _HealthDatabase],
                "Also used by: _HealthDatabase",
                "Service database",
                "Health probe database",
                "postgresql://svc@db.internal/app",
                "postgresql://health@db.internal/app",
            ),
            (
                [_HealthDatabase, _ServiceDatabase],
                "Also used by: _ServiceDatabase (required)",
                "Health probe database",
                "Service database",
                "postgresql://health@db.internal/app",
                "postgresql://svc@db.internal/app",
            ),
        ],
        ids=["required-first", "optional-first"],
    )
    def test_required_and_optional_declarations_promote_to_one_required_entry(
        self,
        configs: list[type[DotEnvConfig]],
        note: str,
        retained_description: str,
        discarded_description: str,
        retained_example: str,
        discarded_example: str,
    ) -> None:
        output = generate_env_example(configs, line_ending="\n")

        assert output.count("\nDATABASE_URL=\n") == 1
        assert "# DATABASE_URL=" not in output
        # The required declaration presents the entry, never the Optional spelling.
        assert "PostgresDsn | None" not in output
        assert "# Type: PostgresDsn" in output
        assert note in output
        # First-occurrence description and example survive requiredness promotion.
        assert f"# {retained_description}\n" in output
        assert discarded_description not in output
        assert f"# Example: DATABASE_URL={retained_example}\n" in output
        assert discarded_example not in output

    def test_promoted_requiredness_honours_comment_required(self) -> None:
        output = generate_env_example(
            [_HealthDatabase, _ServiceDatabase], line_ending="\n", comment_required=True
        )

        assert "\n# DATABASE_URL=\n" in output
        assert "\nDATABASE_URL=\n" not in output

    def test_required_optional_presenter_uses_its_non_optional_type(self) -> None:
        class NullableRequired(DotEnvConfig):
            value: str | None = Field(..., alias="SHARED_VALUE")

        class Defaulted(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE", default="fallback")

        output = generate_env_example([Defaulted, NullableRequired], line_ending="\n")

        assert "# Type: str\n" in output
        assert "str | None" not in output
        assert "\nSHARED_VALUE=\n" in output
        assert "fallback" not in output

    @pytest.mark.parametrize(
        "configs",
        [
            [_PlainToken, _SensitiveToken],
            [_SensitiveToken, _PlainToken],
        ],
        ids=["plain-first", "sensitive-first"],
    )
    def test_sensitivity_tightens_into_one_masked_entry(
        self, configs: list[type[DotEnvConfig]]
    ) -> None:
        output = generate_env_example(configs, line_ending="\n")

        assert generated_value(output, "SHARED_TOKEN") == "your_secret_here"
        assert "plain-default" not in output
        assert "secret-default" not in output
        assert "# Type: str | Constraints: sensitive" in output

    def test_sensitivity_tightening_masks_literal_members_and_choices(self) -> None:
        class Plain(DotEnvConfig):
            mode: Literal["dev", "prod"] = Field(alias="SHARED_MODE", default="dev")
            level: str = Field(alias="SHARED_LEVEL", default="debug", choices=["debug", "info"])
            color: _Color = Field(alias="SHARED_COLOR", default=_Color.RED)

        class Sensitive(DotEnvConfig):
            mode: Literal["dev", "prod"] = Field(
                alias="SHARED_MODE", default="prod", sensitive=True
            )
            level: str = Field(
                alias="SHARED_LEVEL",
                default="info",
                choices=["debug", "info"],
                sensitive=True,
            )
            color: _Color = Field(alias="SHARED_COLOR", default=_Color.GREEN, sensitive=True)

        output = generate_env_example([Sensitive, Plain], line_ending="\n")

        assert "# Type: Literal[<secret>, <secret>] | Constraints: sensitive" in output
        assert "choices=[<secret>, <secret>], sensitive" in output
        assert "# Type: _Color (<secret>, <secret>)" in output
        assert "choices: <secret>, <secret>" in output
        for member in ("dev", "prod", "debug", "info", "red", "green"):
            assert member not in output
        assert generated_value(output, "SHARED_MODE") == "your_secret_here"
        assert generated_value(output, "SHARED_LEVEL") == "your_secret_here"
        assert generated_value(output, "SHARED_COLOR") == "your_secret_here"

    def test_differing_sensitive_defaults_never_conflict(self) -> None:
        class First(DotEnvConfig):
            token: str = Field(alias="SHARED_TOKEN", default="first-secret", sensitive=True)

        class Second(DotEnvConfig):
            token: str = Field(alias="SHARED_TOKEN", default="second-secret", sensitive=True)

        output = generate_env_example([First, Second], line_ending="\n")

        assert generated_value(output, "SHARED_TOKEN") == "your_secret_here"
        assert "first-secret" not in output
        assert "second-secret" not in output

    def test_type_sensitive_choices_must_match_before_declarations_are_merged(self) -> None:
        class First(DotEnvConfig):
            token: SecretStr = Field(alias="SHARED_TOKEN", choices=["first-choice"])

        class Second(DotEnvConfig):
            token: SecretStr = Field(alias="SHARED_TOKEN", choices=["second-choice"])

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([First, Second])

        message = str(exc_info.value)
        assert "SHARED_TOKEN" in message
        assert "differ in constraints" in message
        assert "first-choice" not in message
        assert "second-choice" not in message

    def test_equivalent_secret_choice_wrappers_remain_compatible(self) -> None:
        class Wrapped(DotEnvConfig):
            token: SecretStr = Field(alias="SHARED_TOKEN", choices=[SecretStr("shared-choice")])

        class Plain(DotEnvConfig):
            token: SecretStr = Field(alias="SHARED_TOKEN", choices=["shared-choice"])

        output = generate_env_example([Wrapped, Plain], line_ending="\n")

        assert output.count("\nSHARED_TOKEN=\n") == 1
        assert "shared-choice" not in output

    @pytest.mark.parametrize(
        ("field_type", "wrapped_choice", "plain_choice"),
        [
            pytest.param(
                list[SecretStr],
                [SecretStr("shared-choice")],
                ["shared-choice"],
                id="list-choice",
            ),
            pytest.param(
                dict[str, SecretStr],
                {"key": SecretStr("shared-choice")},
                {"key": "shared-choice"},
                id="dict-choice",
            ),
        ],
    )
    def test_equivalent_nested_secret_collection_choices_remain_compatible(
        self, field_type: Any, wrapped_choice: Any, plain_choice: Any
    ) -> None:
        wrapped = type(
            "Wrapped",
            (DotEnvConfig,),
            {
                "__annotations__": {"tokens": field_type},
                "tokens": Field(alias="SHARED_TOKENS", choices=[wrapped_choice]),
            },
        )
        plain = type(
            "Plain",
            (DotEnvConfig,),
            {
                "__annotations__": {"tokens": field_type},
                "tokens": Field(alias="SHARED_TOKENS", choices=[plain_choice]),
            },
        )

        output = generate_env_example([wrapped, plain], line_ending="\n")

        assert output.count("\nSHARED_TOKENS=\n") == 1
        assert "shared-choice" not in output

    @pytest.mark.parametrize("sensitive", [False, True], ids=["loosely-typed", "sensitive"])
    def test_equivalent_nested_secret_choices_reconcile_for_loosely_typed_fields(
        self, sensitive: bool
    ) -> None:
        """Wrapped and plain nested choices reconcile on loosely typed and sensitive fields."""

        class Wrapped(DotEnvConfig):
            items: Any = Field(
                alias="SHARED_ITEMS",
                default=["shared-choice"],
                choices=[[SecretStr("shared-choice")]],
                sensitive=sensitive,
            )

        class Plain(DotEnvConfig):
            items: Any = Field(
                alias="SHARED_ITEMS",
                default=["shared-choice"],
                choices=[["shared-choice"]],
                sensitive=sensitive,
            )

        assert Wrapped.load_from_dict({}).items == ["shared-choice"]
        assert Plain.load_from_dict({}).items == ["shared-choice"]

        output = generate_env_example([Wrapped, Plain], line_ending="\n")

        assert output.count("SHARED_ITEMS=") == 1
        if sensitive:
            assert "shared-choice" not in output
        else:
            assert "shared-choice" in output

    def test_cyclic_defaults_and_choices_conflict_instead_of_recursing(self) -> None:
        """Cyclic defaults and choices fail reconciliation as a constraint conflict."""

        cyclic: list[object] = []
        cyclic.append(cyclic)

        class First(DotEnvConfig):
            items: Json[object] = Field(alias="SHARED_CYCLE", default=cyclic, choices=[cyclic])

        class Second(DotEnvConfig):
            items: Json[object] = Field(alias="SHARED_CYCLE", default=cyclic, choices=[cyclic])

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([First, Second])

        message = str(exc_info.value)
        assert "SHARED_CYCLE" in message
        assert "differ in constraints" in message

    def test_mismatched_nested_secret_collection_choices_still_conflict(self) -> None:
        class First(DotEnvConfig):
            tokens: list[SecretStr] = Field(alias="SHARED_TOKENS", choices=[["first-choice"]])

        class Second(DotEnvConfig):
            tokens: list[SecretStr] = Field(alias="SHARED_TOKENS", choices=[["second-choice"]])

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([First, Second])

        message = str(exc_info.value)
        assert "SHARED_TOKENS" in message
        assert "differ in constraints" in message
        assert "first-choice" not in message
        assert "second-choice" not in message

    @pytest.mark.parametrize(
        ("first_type", "second_type", "factory"),
        [
            (typing.List[str], list[str], list),  # noqa: UP006  # tests legacy typing.List compatibility
            (typing.Dict[str, int], dict[str, int], dict),  # noqa: UP006  # tests legacy typing.Dict compatibility
            (typing.Tuple[int, ...], tuple[int, ...], tuple),  # noqa: UP006  # tests legacy typing.Tuple compatibility
            (typing.Tuple[()], tuple[()], tuple),  # noqa: UP006  # tests legacy empty Tuple compatibility
            (typing.Set[str], set[str], set),  # noqa: UP006  # tests legacy typing.Set compatibility
            (typing.FrozenSet[str], frozenset[str], frozenset),  # noqa: UP006  # tests legacy typing.FrozenSet compatibility
            (typing.Optional[typing.List[str]], list[str] | None, list),  # noqa: UP006, UP045  # tests legacy Optional[List] compatibility
            (typing.Union[int, str], str | int, None),  # noqa: UP007  # tests legacy Union order-insensitivity
            (typing.List, list, list),  # noqa: UP006  # tests bare typing.List vs builtin list
            (_TagListAlias, typing.List[str], list),  # noqa: UP006  # tests PEP 695 alias vs typing.List
            (_OptionalTagListAlias, list[str] | None, list),
            (Literal["a", "b"], Literal["b", "a"], None),
            (Annotated[typing.List[str], "meta"], Annotated[list[str], "meta"], list),  # noqa: UP006  # tests Annotated wrapping legacy generic
            (
                typing.Union[Annotated[str, ["unhashable"]], int],  # noqa: UP007  # tests unhashable Annotated metadata inside Union
                int | Annotated[str, ["unhashable"]],
                None,
            ),
            (Json[typing.List[str]], Json[list[str]], list),  # noqa: UP006  # tests Json wrapping legacy generic
            (Json[None], Json[None], None),
            (Json[_RecursiveJsonValue], Json[_RecursiveJsonValue], None),
            (
                typing.Callable[[typing.List[str]], int],  # noqa: UP006  # tests typing.Callable vs collections.abc.Callable
                collections.abc.Callable[[list[str]], int],
                None,
            ),
            (
                typing.Callable[..., str],
                collections.abc.Callable[..., str],
                None,
            ),
        ],
        ids=[
            "list",
            "dict",
            "tuple-variadic",
            "tuple-empty",
            "set",
            "frozenset",
            "optional-list",
            "union-reordered",
            "bare-list",
            "pep695-alias-vs-typing-list",
            "pep695-optional-alias",
            "literal-reordered",
            "annotated-generic",
            "union-with-unhashable-annotated",
            "json-generic",
            "json-none",
            "json-recursive-alias",
            "callable-params",
            "callable-ellipsis",
        ],
    )
    def test_equivalent_generic_spellings_reconcile_cleanly(
        self, first_type: object, second_type: object, factory: Any
    ) -> None:
        field_kwargs: dict[str, Any] = {"alias": "SHARED_VALUE"}
        if factory is not None:
            field_kwargs["default_factory"] = factory
        first = _make_single_field_config("Legacy", first_type, Field(**field_kwargs))
        second = _make_single_field_config("Modern", second_type, Field(**field_kwargs))

        output = generate_env_example([first, second], line_ending="\n")

        assert "# Also used by: Modern" in output
        if factory is None:
            assert output.count("\nSHARED_VALUE=\n") == 1
        else:
            expected_value = "[]" if getattr(first_type, "__name__", "").startswith("Json[") else ""
            assert generated_value(output, "SHARED_VALUE") == expected_value

    @pytest.mark.parametrize(
        ("first_type", "second_type"),
        [
            (list[str], list[int]),
            (Literal[1], Literal[True]),
            (str, SecretStr),
            (PostgresDsn, RedisDsn),
            (tuple[()], tuple),
            (Json[list[str]], Json[list[int]]),
            (Json, Json[list[str]]),
            (Annotated[list[str], "a"], Annotated[list[str], "b"]),
            (Annotated[list[str], "a"], list[str]),
            (_Color, str),
            (
                typing.Union[Annotated[str, ["a"]], int],  # noqa: UP007  # tests unhashable union mismatch
                int | Annotated[str, ["b"]],
            ),
            (
                typing.Union[Annotated[str, ["a"]], int],  # noqa: UP007  # tests unhashable vs hashable union mismatch
                str | int,
            ),
        ],
        ids=[
            "list-element-type",
            "literal-int-vs-bool",
            "str-vs-secretstr",
            "postgres-vs-redis-dsn",
            "empty-tuple-vs-bare-tuple",
            "json-inner-type",
            "bare-json-vs-typed-json",
            "annotated-different-metadata",
            "annotated-vs-plain",
            "enum-vs-str",
            "unhashable-union-mismatch",
            "unhashable-vs-hashable-union",
        ],
    )
    def test_genuinely_different_types_fail_closed(
        self, first_type: object, second_type: object
    ) -> None:
        first = _make_single_field_config("First", first_type, Field(alias="SHARED_VALUE"))
        second = _make_single_field_config("Second", second_type, Field(alias="SHARED_VALUE"))

        with pytest.raises(ValueError, match=r"SHARED_VALUE: First and Second differ in type"):
            generate_env_example([first, second])

    def test_differing_validators_conflict_even_when_validator_names_are_hidden(self) -> None:
        def double(value: int, ctx: object) -> int:
            return value * 2

        def triple(value: int, ctx: object) -> int:
            return value * 3

        class First(DotEnvConfig):
            port: int = Field(alias="SHARED_PORT", default=80, validator=double)

        class Second(DotEnvConfig):
            port: int = Field(alias="SHARED_PORT", default=80, validator=triple)

        with pytest.raises(ValueError, match=r"SHARED_PORT.*differ in constraints"):
            generate_env_example([First, Second], include_validators=False)

    @pytest.mark.parametrize("mode", ["before", "after"])
    def test_differing_decorator_validators_conflict_even_when_validator_names_are_hidden(
        self, mode: Literal["before", "after"]
    ) -> None:
        class Plain(DotEnvConfig):
            value: int = Field(alias="SHARED_VALUE", default=1)

        class Hooked(DotEnvConfig):
            value: int = Field(alias="SHARED_VALUE", default=1)

            @field_validator("value", mode=mode)
            def double(self, value: int, ctx: object) -> int:
                return value * 2

        with pytest.raises(ValueError, match=r"SHARED_VALUE.*differ in constraints"):
            generate_env_example([Plain, Hooked], include_validators=False)

    def test_shared_section_with_the_same_decorator_validator_merges(self) -> None:
        class Shared(DotEnvConfig):
            value: int = Field(alias="SHARED_VALUE", default=1)

            @field_validator("value")
            def double(self, value: int, ctx: object) -> int:
                return value * 2

        class First(DotEnvConfig):
            shared: Shared = Field(default_factory=Shared)

        class Second(DotEnvConfig):
            shared: Shared = Field(default_factory=Shared)

        output = generate_env_example([First, Second], line_ending="\n")

        assert output.count("# SHARED_VALUE=1") == 1
        assert "# Also used by: Second" in output

    @pytest.mark.parametrize(
        ("require_exists", "resolve_path"),
        [(True, True), (False, False)],
        ids=["require-exists", "do-not-resolve"],
    )
    def test_differing_path_loading_options_fail_closed(
        self, require_exists: bool, resolve_path: bool
    ) -> None:
        class DefaultPath(DotEnvConfig):
            path: Path = Field(alias="SHARED_PATH", default=Path("data"))

        class DifferentPath(DotEnvConfig):
            path: Path = Field(
                alias="SHARED_PATH",
                default=Path("data"),
                require_exists=require_exists,
                resolve_path=resolve_path,
            )

        with pytest.raises(ValueError, match=r"SHARED_PATH.*differ in constraints"):
            generate_env_example([DefaultPath, DifferentPath])

    def test_differing_reject_blank_flags_fail_closed(self) -> None:
        """A shared entry cannot hide that one root rejects blank values."""

        class Tolerant(DotEnvConfig):
            token: str = Field(alias="SHARED_TOKEN", default="x" * 16, min_length=16)

        class Strict(DotEnvConfig):
            token: str = Field(
                alias="SHARED_TOKEN", default="x" * 16, min_length=16, reject_blank=True
            )

        with pytest.raises(ValueError, match=r"SHARED_TOKEN.*differ in constraints"):
            generate_env_example([Tolerant, Strict])

    @pytest.mark.parametrize(
        ("resolve_path", "require_exists"),
        [(False, False), (True, True)],
        ids=["do-not-resolve", "require-exists"],
    )
    def test_legacy_path_options_on_non_path_fields_still_fail_closed(
        self, resolve_path: bool, require_exists: bool
    ) -> None:
        """Structural comparison sees options that non-Path rendering omits."""

        class PlainText(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE", default="x")

        class DifferentText(DotEnvConfig):
            value: str = Field(
                alias="SHARED_VALUE",
                default="x",
                resolve_path=resolve_path,
                require_exists=require_exists,
            )

        with pytest.raises(ValueError, match=r"SHARED_VALUE.*differ in constraints"):
            generate_env_example([PlainText, DifferentText])

    @pytest.mark.parametrize("kind", ["require_file", "require_dir"])
    def test_redundant_require_exists_beside_a_kind_flag_merges(self, kind: str) -> None:
        """A kind flag already requires existence, so the explicit flag adds nothing."""
        is_file = kind == "require_file"

        class Plain(DotEnvConfig):
            path: Path = Field(
                alias="SHARED_PATH",
                default=Path("data"),
                require_file=is_file,
                require_dir=not is_file,
            )

        class Explicit(DotEnvConfig):
            path: Path = Field(
                alias="SHARED_PATH",
                default=Path("data"),
                require_exists=True,
                require_file=is_file,
                require_dir=not is_file,
            )

        output = generate_env_example([Plain, Explicit], line_ending="\n")

        assert output.count("# SHARED_PATH=data") == 1
        assert "# Also used by: Explicit" in output

    @pytest.mark.parametrize(
        ("require_exists", "require_file", "require_dir", "resolve_relative_to"),
        [
            (False, False, False, "env_dir"),
            (False, True, False, "cwd"),
            (False, False, True, "cwd"),
            (True, False, False, "cwd"),
        ],
        ids=["env-dir-anchor", "require-file", "require-dir", "require-exists"],
    )
    def test_differing_path_requirements_fail_closed(
        self,
        require_exists: bool,
        require_file: bool,
        require_dir: bool,
        resolve_relative_to: Literal["cwd", "env_dir"],
    ) -> None:
        class DefaultPath(DotEnvConfig):
            path: Path = Field(alias="SHARED_PATH", default=Path("data"))

        class DifferentPath(DotEnvConfig):
            path: Path = Field(
                alias="SHARED_PATH",
                default=Path("data"),
                require_exists=require_exists,
                require_file=require_file,
                require_dir=require_dir,
                resolve_relative_to=resolve_relative_to,
            )

        with pytest.raises(ValueError, match=r"SHARED_PATH.*differ in constraints"):
            generate_env_example([DefaultPath, DifferentPath])

    def test_a_file_requirement_and_a_directory_requirement_fail_closed(self) -> None:
        class AsFile(DotEnvConfig):
            path: Path = Field(alias="SHARED_PATH", default=Path("data"), require_file=True)

        class AsDirectory(DotEnvConfig):
            path: Path = Field(alias="SHARED_PATH", default=Path("data"), require_dir=True)

        with pytest.raises(ValueError, match=r"SHARED_PATH.*differ in constraints"):
            generate_env_example([AsFile, AsDirectory])

    def test_differing_strip_pattern_flags_fail_closed(self) -> None:
        class CaseSensitiveStrip(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE", default="x", strip=re.compile("x"))

        class CaseInsensitiveStrip(DotEnvConfig):
            value: str = Field(
                alias="SHARED_VALUE", default="x", strip=re.compile("x", re.IGNORECASE)
            )

        with pytest.raises(ValueError, match=r"SHARED_VALUE.*differ in constraints"):
            generate_env_example([CaseSensitiveStrip, CaseInsensitiveStrip])

    @pytest.mark.parametrize("strip", [True, False], ids=["enabled", "disabled"])
    def test_equivalent_explicit_and_inherited_strip_modes_merge(self, strip: bool) -> None:
        class Explicit(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE", default="x", strip=strip)

        class Inherited(DotEnvConfig):
            strip_strings = strip
            value: str = Field(alias="SHARED_VALUE", default="x")

        output = generate_env_example([Explicit, Inherited], line_ending="\n")

        assert output.count("# SHARED_VALUE=") == 1
        assert "# Also used by: Inherited" in output

    def test_shared_required_section_mounted_under_different_names_merges(self) -> None:
        class Telemetry(DotEnvConfig):
            env_prefix = "TEL_"
            endpoint: str = Field(default="http://localhost:4318")

        class App(DotEnvConfig):
            telemetry: Telemetry | None = Field(...)

        class Worker(DotEnvConfig):
            observability: Telemetry | None = Field(...)

        output = generate_env_example([App, Worker], line_ending="\n")

        assert output.count("# TEL_ENDPOINT=") == 1
        # Setting the retained variable activates the section under either
        # root, so both mounting paths are named.
        assert "activates required section 'telemetry'" in output
        assert "activates required section 'observability'" in output
        assert "# Also used by: Worker" in output

    def test_type_sensitive_defaults_are_never_compared(self) -> None:
        class Primary(DotEnvConfig):
            dsn: PostgresDsn = Field(
                alias="SHARED_DSN", default=PostgresDsn("postgresql://u:p@primary/db")
            )

        class Replica(DotEnvConfig):
            dsn: PostgresDsn = Field(
                alias="SHARED_DSN", default=PostgresDsn("postgresql://u:p@replica/db")
            )

        output = generate_env_example([Primary, Replica], line_ending="\n")

        assert generated_value(output, "SHARED_DSN") == '"postgresql://u:***@primary/db"'
        assert "u:p@primary" not in output
        assert "u:p@replica" not in output

    def test_a_primary_variable_that_is_another_entrys_fallback_alias_keeps_both(self) -> None:
        class PrimaryDb(DotEnvConfig):
            url: str = Field(alias=["DB_URL", "DATABASE_URL"], default="postgresql://localhost/a")

        class AliasDb(DotEnvConfig):
            url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/a")

        output = generate_env_example([PrimaryDb, AliasDb], line_ending="\n")

        assert generated_value(output, "DB_URL") == '"postgresql://localhost/a"'
        assert generated_value(output, "DATABASE_URL") == '"postgresql://localhost/a"'
        assert "# Fallback alias for DB_URL in PrimaryDb" in output

    def test_fallback_alias_coupling_diverges_from_lossless_describe_dotenv(self) -> None:
        class Combined(DotEnvConfig):
            primary_url: str = Field(
                alias=["DB_URL", "DATABASE_URL"],
                default="postgresql://localhost/primary",
            )
            legacy_url: str = Field(
                alias="DATABASE_URL",
                default="postgresql://localhost/legacy",
            )

        template = Combined.generate_env_example(line_ending="\n")
        documented = Combined.describe(output_format="dotenv", line_ending="\n")

        assert "# Fallback alias for DB_URL in Combined\n" in template
        assert "# Fallback alias for DB_URL in Combined" not in documented
        assert template != documented

    def test_incompatible_types_fail_closed_with_names_only(self) -> None:
        class Counter(DotEnvConfig):
            limit: int = Field(alias="SHARED_LIMIT", default=1)

        class Label(DotEnvConfig):
            limit: str = Field(alias="SHARED_LIMIT", default="1")

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([Counter, Label])

        message = str(exc_info.value)
        assert "SHARED_LIMIT" in message
        assert "Counter" in message
        assert "Label" in message
        assert "differ in type" in message
        assert "=1" not in message

    def test_incompatible_defaults_fail_closed_without_values(self) -> None:
        class First(DotEnvConfig):
            host: str = Field(alias="SHARED_HOST", default="alpha")

        class Second(DotEnvConfig):
            host: str = Field(alias="SHARED_HOST", default="beta")

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([First, Second])

        message = str(exc_info.value)
        assert "SHARED_HOST" in message
        assert "First" in message
        assert "Second" in message
        assert "differ in default" in message
        assert "alpha" not in message
        assert "beta" not in message

    def test_incompatible_constraints_fail_closed(self) -> None:
        class Narrow(DotEnvConfig):
            port: int = Field(alias="SHARED_PORT", default=80, ge=1)

        class Wide(DotEnvConfig):
            port: int = Field(alias="SHARED_PORT", default=80, le=1)

        with pytest.raises(ValueError, match=r"SHARED_PORT.*differ in constraints"):
            generate_env_example([Narrow, Wide])

    def test_incompatible_separators_fail_closed(self) -> None:
        class Comma(DotEnvConfig):
            tags: list[str] = Field(alias="SHARED_TAGS", default_factory=list)

        class Semicolon(DotEnvConfig):
            tags: list[str] = Field(alias="SHARED_TAGS", default_factory=list, separator=";")

        with pytest.raises(ValueError, match=r"SHARED_TAGS.*differ in .*separator"):
            generate_env_example([Comma, Semicolon])

    def test_incompatible_drop_empty_fail_closed(self) -> None:
        class Keeping(DotEnvConfig):
            tags: list[str] = Field(alias="SHARED_TAGS", default_factory=list)

        class Dropping(DotEnvConfig):
            tags: list[str] = Field(alias="SHARED_TAGS", default_factory=list, drop_empty=True)

        with pytest.raises(ValueError, match=r"SHARED_TAGS.*differ in .*constraints"):
            generate_env_example([Keeping, Dropping])

    def test_matching_drop_empty_declarations_reconcile(self) -> None:
        class First(DotEnvConfig):
            tags: list[str] = Field(alias="SHARED_TAGS", default_factory=list, drop_empty=True)

        class Second(DotEnvConfig):
            tags: list[str] = Field(alias="SHARED_TAGS", default_factory=list, drop_empty=True)

        output = generate_env_example([First, Second])

        assert generated_value(output, "SHARED_TAGS") == ""
        assert "drop_empty" in output

    def test_incompatible_multiple_of_fail_closed(self) -> None:
        class Even(DotEnvConfig):
            amount: int = Field(alias="SHARED_AMOUNT", default=10, multiple_of=2)

        class Stepped(DotEnvConfig):
            amount: int = Field(alias="SHARED_AMOUNT", default=10, multiple_of=5)

        with pytest.raises(ValueError, match=r"SHARED_AMOUNT.*differ in .*constraints"):
            generate_env_example([Even, Stepped])

    def test_matching_multiple_of_declarations_reconcile(self) -> None:
        class First(DotEnvConfig):
            amount: Decimal = Field(
                alias="SHARED_AMOUNT", default=Decimal("1.00"), multiple_of=Decimal("0.01")
            )

        class Second(DotEnvConfig):
            amount: Decimal = Field(
                alias="SHARED_AMOUNT", default=Decimal("1.00"), multiple_of=Decimal("0.01")
            )

        output = generate_env_example([First, Second])

        assert generated_value(output, "SHARED_AMOUNT") == "1.00"
        assert "multiple_of=0.01" in output

    def test_incompatible_fallback_aliases_fail_closed(self) -> None:
        class Older(DotEnvConfig):
            link: str = Field(alias=["SHARED_LINK", "SHARED_LINK_OLD"], default="x")

        class Newer(DotEnvConfig):
            link: str = Field(alias=["SHARED_LINK", "SHARED_LINK_NEW"], default="x")

        with pytest.raises(ValueError, match=r"SHARED_LINK.*differ in .*fallback_aliases"):
            generate_env_example([Older, Newer])

    def test_an_intra_class_conflict_names_the_competing_fields(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            first: int = Field(default=1)
            second: str = Field(default="x", alias="APP_FIRST")

        with pytest.raises(ValueError) as exc_info:
            generate_env_example(Config)

        message = str(exc_info.value)
        assert "APP_FIRST" in message
        assert "Config.first" in message
        assert "Config.second" in message
        assert "type" in message

    def test_an_intra_class_conflict_across_sections_names_the_dotted_fields(self) -> None:
        class FirstSection(DotEnvConfig):
            value: int = Field(alias="SHARED_VALUE", default=1)

        class SecondSection(DotEnvConfig):
            value: str = Field(alias="SHARED_VALUE", default="1")

        class Config(DotEnvConfig):
            first: FirstSection = Field(default_factory=FirstSection)
            second: SecondSection = Field(default_factory=SecondSection)

        with pytest.raises(ValueError) as exc_info:
            generate_env_example(Config)

        message = str(exc_info.value)
        assert "Config.first.value" in message
        assert "Config.second.value" in message
        assert "differ in type" in message

    def test_module_level_same_named_classes_disambiguate_ownership_note(self) -> None:
        api_config = _make_module_level_config(
            "myapp.api", "Config", field_info=Field(alias="SHARED_URL", default="https://a")
        )
        worker_config = _make_module_level_config(
            "myapp.worker", "Config", field_info=Field(alias="SHARED_URL", default="https://a")
        )

        output = generate_env_example([api_config, worker_config], line_ending="\n")

        assert generated_value(output, "SHARED_URL") == '"https://a"'
        assert "# Also used by: myapp.worker.Config\n" in output
        assert "# Also used by: Config\n" not in output

    def test_module_level_same_named_classes_disambiguate_conflict_error(self) -> None:
        api_config = _make_module_level_config(
            "myapp.api", "Config", field_info=Field(alias="SHARED_URL", default="alpha")
        )
        worker_config = _make_module_level_config(
            "myapp.worker", "Config", field_info=Field(alias="SHARED_URL", default="beta")
        )

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([api_config, worker_config])

        message = str(exc_info.value)
        assert "SHARED_URL: myapp.api.Config and myapp.worker.Config differ in default" in message
        assert "alpha" not in message
        assert "beta" not in message

    def test_classes_sharing_a_qualified_name_never_collapse_to_one_member(self) -> None:
        def config_with(default: str) -> type[DotEnvConfig]:
            class Shared(DotEnvConfig):
                url: str = Field(alias="SHARED_URL", default=default)

            return Shared

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([config_with("alpha"), config_with("beta")])

        message = str(exc_info.value)
        assert "SHARED_URL" in message
        assert " and " in message
        assert "differ in default" in message
        assert "alpha" not in message
        assert "beta" not in message

    def test_one_shared_section_under_differing_root_policies_fails_closed(self) -> None:
        class Shared(DotEnvConfig):
            env_prefix = "SH_"
            url: str = Field(default="literal")

        class NonInterpolating(DotEnvConfig):
            interpolate_values = False
            shared: Shared = Field(default_factory=Shared)

        class Interpolating(DotEnvConfig):
            shared: Shared = Field(default_factory=Shared)

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([NonInterpolating, Interpolating])

        message = str(exc_info.value)
        assert "NonInterpolating.shared.url" in message
        assert "Interpolating.shared.url" in message
        assert "constraints" in message

    def test_distinct_classes_sharing_a_name_are_told_apart(self) -> None:
        def api_config() -> type[DotEnvConfig]:
            class Shared(DotEnvConfig):
                url: int = Field(alias="SHARED_URL", default=1)

            return Shared

        def worker_config() -> type[DotEnvConfig]:
            class Shared(DotEnvConfig):
                url: str = Field(alias="SHARED_URL", default="1")

            return Shared

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([api_config(), worker_config()])

        message = str(exc_info.value)
        assert "api_config.<locals>.Shared" in message
        assert "worker_config.<locals>.Shared" in message

    def test_shared_section_conflict_disambiguates_same_named_roots(self) -> None:
        class Shared(DotEnvConfig):
            url: str = Field(alias="SHARED_URL", default="literal")

        def non_interpolating_root() -> type[DotEnvConfig]:
            class Root(DotEnvConfig):
                interpolate_values = False
                shared: Shared = Field(default_factory=Shared)

            return Root

        def interpolating_root() -> type[DotEnvConfig]:
            class Root(DotEnvConfig):
                shared: Shared = Field(default_factory=Shared)

            return Root

        with pytest.raises(ValueError) as exc_info:
            generate_env_example([non_interpolating_root(), interpolating_root()])

        message = str(exc_info.value)
        assert "non_interpolating_root.<locals>.Root.shared.url" in message
        assert "interpolating_root.<locals>.Root.shared.url" in message
        assert "differ in constraints" in message

    def test_invalid_later_root_prevents_extraction_and_file_write(self, tmp_path: Path) -> None:
        calls: list[str] = []

        def factory() -> str:
            calls.append("called")
            return "value"

        class Valid(DotEnvConfig):
            value: str = Field(default_factory=factory)

        output = tmp_path / ".env.example"
        output.write_bytes(b"existing template")

        with pytest.raises(TypeError, match="DotEnvConfig subclasses"):
            generate_env_example([Valid, object], output=output)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

        assert calls == []
        assert output.read_bytes() == b"existing template"

    def test_primary_variable_names_are_case_sensitive(self) -> None:
        class Upper(DotEnvConfig):
            value: str = Field(alias="SHARED_NAME", default="upper")

        class Lower(DotEnvConfig):
            value: str = Field(alias="shared_name", default="lower")

        output = generate_env_example([Upper, Lower], line_ending="\n")

        assert '# SHARED_NAME="upper"' in output
        assert '# shared_name="lower"' in output
        assert "Also used by" not in output

    def test_a_conflict_leaves_an_existing_output_file_untouched(self, tmp_path: Path) -> None:
        output = tmp_path / ".env.example"
        output.write_text("existing template", encoding="utf-8")

        class First(DotEnvConfig):
            host: str = Field(alias="SHARED_HOST", default="alpha")

        class Second(DotEnvConfig):
            host: str = Field(alias="SHARED_HOST", default="beta")

        with pytest.raises(ValueError, match="SHARED_HOST"):
            generate_env_example([First, Second], output=output)

        assert output.read_text(encoding="utf-8") == "existing template"

    def test_notes_stay_with_their_field_under_section_grouping(self) -> None:
        output = generate_env_example(
            [_ApiSectionRoot, _WorkerSectionRoot, _DatabaseSectionRoot],
            line_ending="\n",
            group_by_section=True,
        )

        lines = output.splitlines()
        token_line = lines.index('# SHARED_TOKEN="t"')
        assert lines[token_line - 1] == "# Fallback alias for DB_URL in _DatabaseSection"
        assert lines[token_line - 2] == "# Also used by: _WorkerSectionRoot"
        assert "# Section: api" in lines
        assert "# Section: worker" not in lines
        assert "# Section: db" in lines
        assert generated_value(output, "DB_URL") == '"postgresql://localhost/db"'

    def test_a_promoted_entry_stays_in_the_first_occurrence_section(self) -> None:
        class ApiSection(DotEnvConfig):
            env_prefix = "API_"
            region: str = Field(default="us")
            token: str = Field(alias="SHARED_TOKEN", default="t")

        class WorkerSection(DotEnvConfig):
            env_prefix = "WORKER_"
            token: str = Field(alias="SHARED_TOKEN")

        class ApiRoot(DotEnvConfig):
            api: ApiSection = Field(default_factory=ApiSection)

        class WorkerRoot(DotEnvConfig):
            worker: WorkerSection = Field(default_factory=WorkerSection)

        output = generate_env_example(
            [ApiRoot, WorkerRoot], line_ending="\n", group_by_section=True
        )

        lines = output.splitlines()
        assert lines.count("# Section: worker") == 0
        token_line = lines.index("SHARED_TOKEN=")
        assert lines[token_line - 1] == "# Also used by: WorkerRoot (required)"
        assert lines.index("# Section: api") < token_line
        assert generated_value(output, "API_REGION") == '"us"'

    def test_notes_survive_suppressed_descriptions_and_examples(self) -> None:
        output = generate_env_example(
            [_ApiSectionRoot, _WorkerSectionRoot],
            line_ending="\n",
            include_descriptions=False,
            include_examples=False,
        )

        lines = output.splitlines()
        token_line = lines.index('# SHARED_TOKEN="t"')
        assert lines[token_line - 1] == "# Also used by: _WorkerSectionRoot"
        assert "# Example:" not in output
        assert "# Type: str" in lines

    def test_generated_template_reads_without_duplicate_key_warnings(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        class ServiceA(DotEnvConfig):
            db_url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/app")
            port: int = Field(default=8000)

        class ServiceB(DotEnvConfig):
            db_url: str = Field(alias="DATABASE_URL", default="postgresql://localhost/app")
            workers: int = Field(default=4)

        example = generate_env_example([ServiceA, ServiceB], line_ending="\n")
        assert generated_value(example, "DATABASE_URL") == '"postgresql://localhost/app"'

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            values = write_generated_env_file(tmp_path, example)

        assert [
            record.message for record in caplog.records if "Duplicate key" in record.message
        ] == []
        assert values["DATABASE_URL"] == "postgresql://localhost/app"
        assert values["PORT"] == "8000"
        assert values["WORKERS"] == "4"


class _ReconciledNestedCreds(DotEnvConfig):
    env_prefix = "NREC_CREDS_"
    token: str = Field(default="nested-default")


class _ReconciledPublicRoot(DotEnvConfig):
    env_prefix = "NREC_PUBLIC_"
    creds: _ReconciledNestedCreds = Field(default_factory=_ReconciledNestedCreds)


class _ReconciledSecretRoot(DotEnvConfig):
    env_prefix = "NREC_SECRET_"
    creds: _ReconciledNestedCreds = Field(default_factory=_ReconciledNestedCreds, sensitive=True)


class TestNestedSensitiveSectionReconciliation:
    """A section mounted sensitively tightens every leaf across roots."""

    @pytest.mark.parametrize("reverse", [False, True], ids=["public-first", "sensitive-first"])
    def test_shared_section_sensitivity_tightens_in_both_orders(self, reverse: bool) -> None:
        configs = (
            [_ReconciledSecretRoot, _ReconciledPublicRoot]
            if reverse
            else [_ReconciledPublicRoot, _ReconciledSecretRoot]
        )

        output = generate_env_example(configs, line_ending="\n")

        assert generated_value(output, "NREC_CREDS_TOKEN") == "your_secret_here"
        assert "nested-default" not in output
        assert "# Type: str | Constraints: sensitive" in output
        # A section is not an environment variable: no phantom container key.
        assert "NREC_PUBLIC_CREDS" not in output
        assert "NREC_SECRET_CREDS" not in output

    @pytest.mark.parametrize("reverse", [False, True], ids=["public-first", "sensitive-first"])
    def test_unresolved_alias_in_a_sensitively_mounted_section_is_redacted(
        self, reverse: bool
    ) -> None:
        namespace: dict[str, Any] = {}
        exec(
            "from dotenvmodel import DotEnvConfig, Field\n"
            "type Worker = \"int | Literal['hunter2-secret']\"\n"
            "class Creds(DotEnvConfig):\n"
            "    env_prefix = 'NREC_ALIAS_CREDS_'\n"
            "    worker: Worker = Field(default=7)\n"
            "class PublicRoot(DotEnvConfig):\n"
            "    creds: Creds = Field(default_factory=Creds)\n"
            "class SecretRoot(DotEnvConfig):\n"
            "    creds: Creds = Field(default_factory=Creds, sensitive=True)\n",
            namespace,
        )
        configs = (
            [namespace["SecretRoot"], namespace["PublicRoot"]]
            if reverse
            else [namespace["PublicRoot"], namespace["SecretRoot"]]
        )

        with pytest.raises(TypeAliasResolutionError) as exc_info:
            generate_env_example(configs, line_ending="\n")

        assert "hunter2-secret" not in str(exc_info.value)
        assert "details were redacted because the field is sensitive" in str(exc_info.value)

    @pytest.mark.parametrize("recursive", [True, False], ids=["recursive", "shallow"])
    @pytest.mark.parametrize("reverse", [False, True], ids=["public-first", "sensitive-first"])
    def test_unresolved_section_alias_is_redacted_across_roots(
        self, recursive: bool, reverse: bool
    ) -> None:
        namespace: dict[str, Any] = {}
        exec(
            "from typing import Literal\n"
            "from dotenvmodel import DotEnvConfig, Field\n"
            "type Section = \"MissingSection | Literal['hunter2-section-secret']\"\n"
            "class PublicRoot(DotEnvConfig):\n"
            "    env_prefix = 'NREC_ALIAS_SECTION_'\n"
            "    section: Section = Field(default=None)\n"
            "class SecretRoot(DotEnvConfig):\n"
            "    env_prefix = 'NREC_ALIAS_SECTION_'\n"
            "    section: Section = Field(default=None, sensitive=True)\n",
            namespace,
        )
        configs = (
            [namespace["SecretRoot"], namespace["PublicRoot"]]
            if reverse
            else [namespace["PublicRoot"], namespace["SecretRoot"]]
        )

        with pytest.raises(TypeAliasResolutionError) as exc_info:
            generate_env_example(configs, recursive=recursive, line_ending="\n")

        assert "hunter2-section-secret" not in str(exc_info.value)
        assert "details were redacted because the field is sensitive" in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None


class TestDisjointLiteralUnionReconciliation:
    """Equivalent ``Literal | Scalar`` spellings merge; genuinely different ones fail."""

    @pytest.mark.parametrize(
        "optional_first", [True, False], ids=["optional-first", "required-first"]
    )
    def test_optional_arm_promotes_to_one_required_non_optional_entry(
        self, optional_first: bool
    ) -> None:
        class Defaulted(DotEnvConfig):
            workers: int | Literal["auto"] = Field(default="auto", alias="SHARED_WORKERS")

        class RequiredOptional(DotEnvConfig):
            workers: int | Literal["auto"] | None = Field(..., alias="SHARED_WORKERS")

        configs = [RequiredOptional, Defaulted] if optional_first else [Defaulted, RequiredOptional]
        output = generate_env_example(configs, line_ending="\n")

        assert output.count("SHARED_WORKERS=") == 1
        assert "\nSHARED_WORKERS=\n" in output
        assert "# Type: int | Literal[auto]\n" in output
        assert "| None" not in output
        note = "Defaulted" if optional_first else "RequiredOptional (required)"
        assert f"# Also used by: {note}" in output

    def test_optional_arm_is_ignored_when_optionality_matches(self) -> None:
        class Defaulted(DotEnvConfig):
            workers: int | Literal["auto"] = Field(default="auto", alias="SHARED_WORKERS")

        class OptionalDefaulted(DotEnvConfig):
            workers: int | Literal["auto"] | None = Field(default="auto", alias="SHARED_WORKERS")

        output = generate_env_example([Defaulted, OptionalDefaulted], line_ending="\n")

        assert output.count("SHARED_WORKERS=") == 1
        assert generated_value(output, "SHARED_WORKERS") == "auto"

    @pytest.mark.parametrize(
        "split_type",
        [
            Literal["b"] | int | Literal["a"],
            Literal["a"] | Literal["b"] | int,
        ],
        ids=["split-arms", "arm-order"],
    )
    def test_split_and_combined_scalar_literal_unions_reconcile(self, split_type: Any) -> None:
        combined = _make_single_field_config(
            "CombinedScalar",
            Literal["a", "b"] | int,
            Field(default=1, alias="SHARED_LEVEL"),
        )
        split = _make_single_field_config(
            "SplitScalar", split_type, Field(default=1, alias="SHARED_LEVEL")
        )

        output = generate_env_example([combined, split], line_ending="\n")

        assert output.count("SHARED_LEVEL=") == 1
        assert generated_value(output, "SHARED_LEVEL") == "1"

    @pytest.mark.parametrize(
        "split_type",
        [
            Literal["b"] | Literal["a"],
            Literal["a"] | Literal["b"],
        ],
        ids=["split-arms", "arm-order"],
    )
    def test_combined_and_split_literal_only_fields_reconcile(self, split_type: Any) -> None:
        combined = _make_single_field_config(
            "CombinedTier",
            Literal["a", "b"],
            Field(default="a", alias="SHARED_TIER"),
        )
        split = _make_single_field_config(
            "SplitTier", split_type, Field(default="a", alias="SHARED_TIER")
        )

        output = generate_env_example([combined, split], line_ending="\n")

        assert output.count("SHARED_TIER=") == 1
        assert generated_value(output, "SHARED_TIER") == '"a"'

    def test_enum_scalar_union_reconciliation_ignores_literal_arm_order(self) -> None:
        combined = _make_single_field_config(
            "CombinedEnum",
            _Color | Literal["a", "b"],
            Field(default=_Color.RED, alias="SHARED_MODE"),
        )
        split = _make_single_field_config(
            "SplitEnum",
            Literal["b"] | _Color | Literal["a"],
            Field(default=_Color.RED, alias="SHARED_MODE"),
        )

        output = generate_env_example([combined, split], line_ending="\n")

        assert output.count("SHARED_MODE=") == 1
        assert generated_value(output, "SHARED_MODE") == "red"

    def test_sensitivity_tightening_masks_union_defaults_types_and_choices(self) -> None:
        class Plain(DotEnvConfig):
            mode: _Color | Literal["hunter2-auto"] = Field(
                default="hunter2-auto", alias="SHARED_MODE"
            )

        class Sensitive(DotEnvConfig):
            mode: _Color | Literal["hunter2-auto"] = Field(
                default="hunter2-auto", alias="SHARED_MODE", sensitive=True
            )

        output = generate_env_example([Plain, Sensitive], line_ending="\n")

        assert output.count("SHARED_MODE=") == 1
        assert "# SHARED_MODE=your_secret_here" in output
        assert "hunter2" not in output
        assert "Literal[<secret>]" in output
        assert "choices: <secret>, <secret>, <secret>, sensitive" in output

    def test_genuinely_different_scalar_arms_fail_closed(self) -> None:
        class IntegerArm(DotEnvConfig):
            budget: int | Literal["auto"] = Field(default="auto", alias="SHARED_BUDGET")

        class FloatArm(DotEnvConfig):
            budget: float | Literal["auto"] = Field(default="auto", alias="SHARED_BUDGET")

        with pytest.raises(ValueError, match=r"SHARED_BUDGET.*differ in type"):
            generate_env_example([IntegerArm, FloatArm], line_ending="\n")

    def test_different_literal_member_sets_fail_closed(self) -> None:
        class First(DotEnvConfig):
            level: Literal["a", "b"] | int = Field(default=1, alias="SHARED_LEVEL")

        class Second(DotEnvConfig):
            level: Literal["a"] | int = Field(default=1, alias="SHARED_LEVEL")

        with pytest.raises(ValueError, match=r"SHARED_LEVEL.*differ in type"):
            generate_env_example([First, Second], line_ending="\n")
