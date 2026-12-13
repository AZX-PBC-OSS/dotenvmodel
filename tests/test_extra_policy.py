"""Tests for the class-level ``extra_policy`` unknown-key handling.

``extra_policy`` turns the load's prefix scope into a checked namespace:
``"ignore"`` (the default) does not scan, ``"warn"`` logs one names-only
warning per load, and ``"forbid"`` raises an ``UnknownFieldError`` per unknown
key. The policy of the class a caller loads governs its whole nested tree.

A strict policy needs a prefix scope whenever its scan includes the process
environment (the default ``extra_policy_scope="all"``): either a non-empty root
``env_prefix``, or — for an empty-prefix root container — nested sections whose
``env_prefix`` values cover every leaf.
A leaf may also scope itself with an explicit alias, so aliased leaves are
fine on an empty-prefix root. A leaf with neither a prefix nor an alias is
rejected before any dotfile I/O, naming the exact field.

Known non-field variables are exempted from the scan by exact name
(``extra_ignored_vars``) or by literal, case-sensitive name prefix
(``extra_ignored_prefixes``). Both accumulate across the nested tree, and
neither supplies the prefix scope a strict policy requires.

``extra_policy_scope`` decides which sources that scan checks: the default
``"all"`` checks the process environment (when the load reads it) and the
``.env`` values, while ``"dotenv"`` checks only the ``.env`` values — and a
``load_from_dict()`` dict's own keys. It never changes which sources supply
field values, so an unprefixed config can keep ``read_environ=True`` while
enforcing a strict policy on its own dotfiles.
"""

from pathlib import Path
from typing import Any, ClassVar, Literal

import pytest

import dotenvmodel._extra_policy as _extra_policy
from dotenvmodel import (
    DotEnvConfig,
    Field,
    LoadParams,
    MultipleValidationErrors,
    TypeCoercionError,
    UnknownFieldError,
    ValidationError,
    inspect_env_vars,
)
from dotenvmodel.exceptions import ConstraintViolationError
from tests.conftest import simulate_windows_environ

# PEP 695 aliases keep these cross-references lazy, so the cycle is declared
# the way a user would declare it.
type _CyclicChild = _CyclicSection | None
type _CyclicParent = _UnprefixedCyclicRoot | None

# A self-referential alias no tree walk can expand, used to prove a strict
# policy defers to the field-scoped error instead of scanning a partial schema.
type _UnresolvableAlias = int | list[_UnresolvableAlias]


class _UnprefixedCyclicRoot(DotEnvConfig):
    """Root of a cyclic schema that also owns the unprefixed namespace."""

    env_prefix = ""
    extra_policy = "forbid"
    child: _CyclicChild = Field(default=None)


class _CyclicSection(DotEnvConfig):
    """Section closing the cycle by pointing back at the root."""

    env_prefix = "DB_"
    parent: _CyclicParent = Field(default=None)


type _ScopedCyclicChild = _ScopedCyclicSection | None
type _ScopedCyclicParent = _DotenvScopedCyclicRoot | None


class _DotenvScopedCyclicRoot(DotEnvConfig):
    """Root of a cyclic schema that checks only its own dotfiles."""

    env_prefix = ""
    extra_policy = "forbid"
    extra_policy_scope = "dotenv"
    child: _ScopedCyclicChild = Field(default=None)


class _ScopedCyclicSection(DotEnvConfig):
    """Section closing the dotenv-scoped cycle by pointing back at the root."""

    env_prefix = "DB_"
    parent: _ScopedCyclicParent = Field(default=None)


def _simple_config(
    *,
    policy: Literal["ignore", "warn", "forbid"] = "ignore",
    prefix: str = "APP_",
) -> type[Any]:
    """A prefixed config class with an int ``port`` field and the given policy."""

    class Config(DotEnvConfig):
        env_prefix = prefix
        extra_policy = policy
        port: int = Field(default=1)

    return Config


def _allowlisted_config(policy: Literal["ignore", "warn", "forbid"]) -> type[Any]:
    """A prefixed config exempting ``APP_LEGACY_FLAG`` from the unknown-key scan."""

    class Config(DotEnvConfig):
        env_prefix = "APP_"
        extra_policy = policy
        extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
        port: int = Field(default=1)

    return Config


def _prefix_exempt_config(policy: Literal["ignore", "warn", "forbid"]) -> type[Any]:
    """A prefixed config exempting two shared runtime namespaces from the scan."""

    class Config(DotEnvConfig):
        env_prefix = "APP_"
        extra_policy = policy
        extra_ignored_prefixes = frozenset({"APP_OTEL_", "APP_FEATURE_"})
        port: int = Field(default=1)

    return Config


def _cloud_tree(policy: Literal["warn", "forbid"], ignored_prefixes: frozenset[str]) -> type[Any]:
    """A `CLOUD_` root holding a more-specific `CLOUD_AI_` child section."""

    class CloudAi(DotEnvConfig):
        env_prefix = "CLOUD_AI_"
        endpoint: str = Field(default="")

    class Cloud(DotEnvConfig):
        env_prefix = "CLOUD_"
        extra_policy = policy
        extra_ignored_prefixes = ignored_prefixes
        region: str = Field(default="eu")
        ai: CloudAi = Field(default_factory=CloudAi)

    return Cloud


def _nested_configs(
    root_policy: Literal["ignore", "warn", "forbid"],
    nested_policy: Literal["ignore", "warn", "forbid"],
) -> tuple[type[Any], type[Any]]:
    """A root class holding one nested config, each with its own policy."""

    class Nested(DotEnvConfig):
        env_prefix = "APP_DB_"
        extra_policy = nested_policy
        host: str = Field(default="localhost")

    class Root(DotEnvConfig):
        env_prefix = "APP_"
        extra_policy = root_policy
        db: Nested = Field(default_factory=Nested)

    return Root, Nested


class _DatabaseSection(DotEnvConfig):
    """A `DB_`-prefixed child section used as a scoped leaf by these tests."""

    env_prefix = "DB_"
    host: str = Field(default="localhost")
    port: int = Field(default=5432, le=65535)


class _CacheSection(DotEnvConfig):
    """A `CACHE_`-prefixed child section used as a second scope by these tests."""

    env_prefix = "CACHE_"
    ttl: int = Field(default=60)


def _empty_prefix_container(policy: Literal["warn", "forbid"]) -> type[Any]:
    """An empty-prefix root whose leaves all live under prefixed child sections."""

    class Root(DotEnvConfig):
        env_prefix = ""
        extra_policy = policy
        db: _DatabaseSection = Field(default_factory=_DatabaseSection)
        cache: _CacheSection = Field(default_factory=_CacheSection)

    return Root


def _unprefixed_leaf_root(policy: Literal["warn", "forbid"] = "forbid") -> type[Any]:
    """An empty-prefix root with a prefixed child section and one unprefixed leaf."""

    class Root(DotEnvConfig):
        env_prefix = ""
        extra_policy = policy
        debug: bool = Field(default=False)
        db: _DatabaseSection = Field(default_factory=_DatabaseSection)

    return Root


def _dotenv_scoped_config(policy: Literal["warn", "forbid"] = "forbid") -> type[Any]:
    """An unprefixed root whose strict policy checks only its own dotfiles."""

    class Config(DotEnvConfig):
        extra_policy = policy
        extra_policy_scope = "dotenv"
        port: int = Field(default=8000)
        url: str = Field(default="${BASE}/api")

    return Config


def _case_folded_config(
    policy: Literal["warn", "forbid"] = "forbid",
    scope: Literal["all", "dotenv"] = "all",
) -> type[Any]:
    """A strict ``APP_`` config whose field spellings are its only exact inputs."""

    class Config(DotEnvConfig):
        env_prefix = "APP_"
        extra_policy = policy
        extra_policy_scope = scope
        port: int = Field(default=1)
        host: str = Field(default="localhost")

    return Config


def _mixed_case_prefix_config() -> type[Any]:
    """A strict tree whose declared spelling is mixed case, as Windows reads it."""

    class Config(DotEnvConfig):
        env_prefix = "App_"
        extra_policy = "forbid"
        host: str = Field(default="localhost")

    return Config


class TestIgnorePolicy:
    def test_unknown_prefixed_variable_is_ignored_without_warning(
        self, monkeypatch, caplog
    ) -> None:
        """An unknown prefixed variable is simply invisible under the default policy."""
        config_cls = _simple_config()

        monkeypatch.delenv("APP_PORT", raising=False)
        monkeypatch.setenv("APP_TYPO", "1")
        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load(read_dotfiles=False)

        assert config.port == 1
        assert caplog.records == []


class TestWarnPolicy:
    def test_one_warning_lists_unknown_keys_sorted(self, monkeypatch, caplog) -> None:
        config_cls = _simple_config(policy="warn")

        monkeypatch.setenv("APP_ZEBRA", "1")
        monkeypatch.setenv("APP_ALPHA", "2")
        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config_cls.load(read_dotfiles=False)

        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert message.index("APP_ALPHA") < message.index("APP_ZEBRA")

    def test_warning_names_keys_without_values(self, monkeypatch, caplog) -> None:
        """A stray secret in an unknown variable must not reach the log."""
        config_cls = _simple_config(policy="warn")

        monkeypatch.setenv("APP_LEAKED_SECRET", "hunter2")
        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config_cls.load(read_dotfiles=False)

        message = " ".join(record.getMessage() for record in caplog.records)
        assert "APP_LEAKED_SECRET" in message
        assert "hunter2" not in message

    def test_warning_inlines_close_matches_and_names_others_bare(self, monkeypatch, caplog) -> None:
        config_cls = _simple_config(policy="warn")
        monkeypatch.setenv("APP_PROT", "9000")
        monkeypatch.setenv("APP_ZZZ", "1")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config_cls.load(read_dotfiles=False)

        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "in scope: APP_PROT (did you mean: APP_PORT?), APP_ZZZ." in message
        assert "9000" not in message

    def test_no_warning_when_every_key_is_recognized(self, tmp_path: Path, caplog) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "warn"
            port: int = Field(default=1)
            db_url: str = Field(default="", alias="APP_DATABASE_URL")

        (tmp_path / ".env").write_text("APP_PORT=2\nAPP_DATABASE_URL=postgres://db\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.port == 2
        assert config.db_url == "postgres://db"
        assert caplog.records == []

    def test_no_warning_for_a_fallback_alias(self, tmp_path: Path, caplog) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "warn"
            api_key: str = Field(default="", alias=["APP_NEW_KEY", "APP_OLD_KEY"])

        (tmp_path / ".env").write_text("APP_OLD_KEY=legacy\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.api_key == "legacy"
        assert caplog.records == []


class TestForbidPolicy:
    def test_unknown_key_raises_a_values_free_error(self) -> None:
        config_cls = _simple_config(policy="forbid")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({"APP_PORT": "2", "APP_PROT": "9000"})

        error = exc_info.value
        assert error.env_var_name == "APP_PROT"
        assert error.field_name == "APP_PROT"
        assert error.value is None
        assert isinstance(error, ValidationError)
        assert error.suggestions == ("APP_PORT",)
        assert "Did you mean: APP_PORT?" in error.error_msg
        assert "Environment variable: APP_PROT\nDid you mean: APP_PORT?\nHint:" in str(error)
        assert "9000" not in str(error)

    def test_multiple_unknown_keys_aggregate_sorted(self) -> None:
        config_cls = _simple_config(policy="forbid")

        with pytest.raises(MultipleValidationErrors) as exc_info:
            config_cls.load_from_dict({"APP_ZED": "1", "APP_ALPHA": "2"})

        assert [error.env_var_name for error in exc_info.value.errors] == [
            "APP_ALPHA",
            "APP_ZED",
        ]
        assert all(isinstance(error, UnknownFieldError) for error in exc_info.value.errors)

    def test_unknown_keys_aggregate_with_field_errors(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            port: int = Field(default=1, le=10)

        with pytest.raises(MultipleValidationErrors) as exc_info:
            Config.load_from_dict({"APP_PORT": "999", "APP_TYPO": "1"})

        errors = exc_info.value.errors
        assert len(errors) == 2
        assert [e.env_var_name for e in errors if isinstance(e, UnknownFieldError)] == ["APP_TYPO"]
        assert any(isinstance(e, ConstraintViolationError) for e in errors)

    def test_reload_enforces_the_policy(self, monkeypatch) -> None:
        config_cls = _simple_config(policy="forbid")
        config = config_cls.load(read_dotfiles=False)
        before = dict(vars(config))

        monkeypatch.setenv("APP_PORT", "2")
        monkeypatch.setenv("APP_TYPO", "1")
        with pytest.raises(UnknownFieldError):
            config.reload()

        # A rejected reload commits nothing, including the accepted field.
        assert vars(config) == before
        assert config.port == 1

    @pytest.mark.parametrize("policy", ["warn", "forbid"])
    def test_validate_false_bypasses_enforcement(
        self, policy: Literal["warn", "forbid"], caplog
    ) -> None:
        config_cls = _simple_config(policy=policy)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load_from_dict({"APP_PORT": "2", "APP_TYPO": "1"}, validate=False)

        assert config.port == 2
        assert caplog.records == []


class TestCloseMatchSuggestions:
    """An unknown key is reported with the declared names it most resembles."""

    def test_warning_is_unchanged_when_no_key_has_a_close_match(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        config_cls = _simple_config(policy="warn")
        monkeypatch.setenv("APP_ALPHA", "1")
        monkeypatch.setenv("APP_ZEBRA", "2")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config_cls.load(read_dotfiles=False)

        message = " ".join(record.getMessage() for record in caplog.records)
        assert message == (
            "Config extra_policy='warn': unknown environment variable(s) in scope: "
            "APP_ALPHA, APP_ZEBRA. Remove them, add matching fields, list them "
            "in extra_ignored_vars or extra_ignored_prefixes, or set "
            "extra_policy='forbid' to raise instead."
        )

    def test_forbid_reload_carries_the_close_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config_cls = _simple_config(policy="forbid")
        config = config_cls.load(read_dotfiles=False)
        monkeypatch.setenv("APP_PROT", "9000")

        with pytest.raises(UnknownFieldError) as exc_info:
            config.reload()

        assert exc_info.value.suggestions == ("APP_PORT",)
        assert "Did you mean: APP_PORT?" in str(exc_info.value)

    def test_nested_typo_suggests_the_nested_declared_name(self) -> None:
        class Database(DotEnvConfig):
            env_prefix = "APP_DB_"
            host: str = Field(default="localhost")

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            database: Database = Field(default_factory=Database)

        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load_from_dict({"APP_DB_HOTS": "db"})

        assert exc_info.value.suggestions == ("APP_DB_HOST",)

    def test_alias_typo_suggests_the_declared_alias(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            api_key: str = Field(default="", alias="APP_API_KEY")

        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load_from_dict({"APP_API_KEI": "x"})

        assert exc_info.value.suggestions == ("APP_API_KEY",)

    def test_extra_ignored_vars_are_never_offered_as_a_spelling(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "warn"
            extra_ignored_vars = frozenset({"APP_TELEMETRY_ENDPOINT"})
            port: int = Field(default=1)

        monkeypatch.setenv("APP_TELEMETRY_ENDPOIN", "1")
        with caplog.at_level("WARNING", logger="dotenvmodel"):
            Config.load(read_dotfiles=False)

        message = " ".join(record.getMessage() for record in caplog.records)
        assert "in scope: APP_TELEMETRY_ENDPOIN." in message
        assert "did you mean" not in message

    def test_clean_load_builds_no_suggestion_index(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # The index build has no other observable effect, so patching the
        # module's builder is the only way to prove the lazy contract.
        def fail(*args: object, **kwargs: object) -> object:
            raise AssertionError("built a suggestion index for a clean load")

        monkeypatch.setattr(_extra_policy, "_build_suggestion_index", fail)
        config_cls = _simple_config(policy="warn")
        (tmp_path / ".env").write_text("APP_PORT=2\n")

        assert config_cls.load(env_dir=tmp_path, read_environ=False).port == 2

    def test_ignored_policy_builds_no_suggestion_index(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*args: object, **kwargs: object) -> object:
            raise AssertionError("built a suggestion index for an ignored policy")

        monkeypatch.setattr(_extra_policy, "_build_suggestion_index", fail)
        monkeypatch.setenv("APP_TYPO", "1")

        assert _simple_config(policy="ignore").load(read_dotfiles=False).port == 1

    def test_unresolvable_alias_defers_without_building_the_index(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*args: object, **kwargs: object) -> object:
            raise AssertionError("built a suggestion index before the schema resolved")

        monkeypatch.setattr(_extra_policy, "_build_suggestion_index", fail)

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "warn"
            value: _UnresolvableAlias = Field(default=None)

        with pytest.raises(TypeCoercionError):
            Config.load_from_dict({"APP_TYPO": "1"})


class TestClassVarIsNotAnEnvironmentVariable:
    def test_classvar_name_is_an_unknown_variable_under_forbid(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            TOKEN: ClassVar[str] = "class-state"

        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load_from_dict({"APP_TOKEN": "from-environment"})

        assert exc_info.value.env_var_name == "APP_TOKEN"
        assert Config.TOKEN == "class-state"


class TestNestedTree:
    def test_root_policy_covers_nested_prefixes(self) -> None:
        root_cls, _ = _nested_configs("forbid", "ignore")

        with pytest.raises(UnknownFieldError) as exc_info:
            root_cls.load_from_dict({"APP_DB_TYPO": "1"})

        assert exc_info.value.env_var_name == "APP_DB_TYPO"

    def test_nested_policy_is_not_applied_during_a_root_load(self) -> None:
        root_cls, _ = _nested_configs("ignore", "forbid")

        config = root_cls.load_from_dict({"APP_DB_TYPO": "1"})

        assert config.db.host == "localhost"

    def test_nested_class_loaded_directly_uses_its_own_policy(self) -> None:
        _, nested_cls = _nested_configs("ignore", "forbid")

        with pytest.raises(UnknownFieldError) as exc_info:
            nested_cls.load_from_dict({"APP_DB_TYPO": "1"})

        assert exc_info.value.env_var_name == "APP_DB_TYPO"

    def test_one_warning_per_root_load(self, caplog) -> None:
        """A nested load must not emit its own duplicate warning."""
        root_cls, _ = _nested_configs("warn", "warn")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            root_cls.load_from_dict({"APP_DB_TYPO": "1"})

        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "APP_DB_TYPO" in warnings[0].getMessage()

    def test_deeply_nested_leaf_names_are_recognized(self) -> None:
        """The root policy's schema walk reaches leaves below the first nested level."""

        class Inner(DotEnvConfig):
            env_prefix = "APP_DEEP_INNER_"
            value: int = Field(default=7)

        class Mid(DotEnvConfig):
            env_prefix = "APP_DEEP_MID_"
            inner: Inner = Field(default_factory=Inner)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            mid: Mid = Field(default_factory=Mid)

        config = Root.load_from_dict({"APP_DEEP_INNER_VALUE": "42"})

        assert config.mid.inner.value == 42

    def test_optional_nested_section_is_recognised_by_the_scan(self) -> None:
        """An optional section's leaves are part of the tree the loader reads."""

        class Nested(DotEnvConfig):
            env_prefix = "APP_NESTED_"
            port: int = Field(default=1)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            nested: Nested | None = Field(default=None)

        config = Root.load_from_dict({"APP_NESTED_PORT": "2"})

        assert config.nested is not None
        assert config.nested.port == 2

    def test_a_typo_in_an_optional_section_is_reported(self) -> None:
        """The optional section's own prefix joins the scanned scope."""

        class Nested(DotEnvConfig):
            env_prefix = "APP_NESTED_"
            port: int = Field(default=1)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            nested: Nested | None = Field(default=None)

        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load_from_dict({"APP_NESTED_PORT": "2", "APP_NESTED_PROT": "3"})

        assert exc_info.value.env_var_name == "APP_NESTED_PROT"

    def test_optional_section_fallback_aliases_are_recognised(self) -> None:
        """Every alias of an optional section's leaf is a known key, so a load
        that supplies only a fallback alias passes the strict scan while a
        near-miss of that alias is still reported."""

        class Service(DotEnvConfig):
            env_prefix = "APP_SERVICE_"
            tier: Literal["Dev", "Prod"] = Field(
                default="dev",
                alias=["APP_SERVICE_NEW_TIER", "APP_SERVICE_OLD_TIER"],
                case_sensitive=False,
            )

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            service: Service | None = Field(default=None)

        config = Root.load_from_dict({"APP_SERVICE_OLD_TIER": "prod"})

        assert config.service is not None
        assert config.service.tier == "Prod"

        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load_from_dict({"APP_SERVICE_NEW_TIER": "prod", "APP_SERVICE_TIER_TYPO": "prod"})

        assert exc_info.value.env_var_name == "APP_SERVICE_TIER_TYPO"


class TestCandidateScope:
    def test_mixed_empty_prefix_root_brings_bare_leaves_into_scope(self) -> None:
        """A bare leaf on an empty-prefix root has no boundary, so typos are seen."""
        config_cls = _unprefixed_leaf_root("forbid")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({"DEBG": "1"})

        assert exc_info.value.env_var_name == "DEBG"

    def test_mixed_empty_prefix_root_keeps_prefixed_children_in_scope(self) -> None:
        config_cls = _unprefixed_leaf_root("forbid")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({"DB_TYPO": "1"})

        assert exc_info.value.env_var_name == "DB_TYPO"

    def test_mixed_empty_prefix_root_still_reports_declared_child_prefixes(self) -> None:
        """An unscoped mixed root still exposes its children's prefixes via env_prefixes()."""
        config_cls = _unprefixed_leaf_root("forbid")

        assert config_cls.env_prefixes() == frozenset({"DB_"})

    def test_prefixed_container_leaves_unprefixed_keys_out_of_scope(self) -> None:
        """Only the mixed root is unscoped; a pure container still has a boundary."""
        config_cls = _empty_prefix_container("forbid")

        config = config_cls.load_from_dict({"DB_PORT": "6543", "DEBG": "1"})

        assert config.db.port == 6543

    def test_dict_field_name_in_prefix_scope_is_recognized(self) -> None:
        """A dict key consumed through the field-name fallback is not an extra key."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            APP_PORT: int = Field(default=1)

        config = Config.load_from_dict({"APP_PORT": "2"})

        assert config.APP_PORT == 2

    def test_environment_load_does_not_use_the_dict_field_name_fallback(self, monkeypatch) -> None:
        """The Python field-name fallback is source-specific to dictionary loads."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            APP_PORT: int = Field(default=1)

        monkeypatch.setenv("APP_PORT", "2")

        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load(read_dotfiles=False)

        assert exc_info.value.env_var_name == "APP_PORT"

    def test_absolute_alias_in_scope_is_recognized(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            db_url: str = Field(default="", alias="APP_DATABASE_URL")

        assert Config.load_from_dict({"APP_DATABASE_URL": "postgres://db"}).db_url == (
            "postgres://db"
        )

    def test_every_declared_fallback_alias_is_recognized(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            api_key: str = Field(default="", alias=["APP_NEW_KEY", "APP_OLD_KEY"])

        assert Config.load_from_dict({"APP_OLD_KEY": "legacy"}).api_key == "legacy"

        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load_from_dict({"APP_OTHER_KEY": "unrecognised"})

        assert exc_info.value.env_var_name == "APP_OTHER_KEY"

    def test_selector_variable_is_exempt(self, monkeypatch) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            extra_policy = "forbid"
            port: int = Field(default=1)

        monkeypatch.setenv("APP_ENVIRONMENT", "prod")

        assert Config.load(read_dotfiles=False).loaded_with().env == "prod"

    def test_nested_selector_variable_is_unknown_during_a_root_load(self) -> None:
        """Only the root selector is read; an inert nested selector is an unknown key."""

        class Nested(DotEnvConfig):
            env_prefix = "APP_DB_"
            env_selector_var = "APP_DB_ENVIRONMENT"
            host: str = Field(default="localhost")

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            db: Nested = Field(default_factory=Nested)

        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load_from_dict({"APP_DB_ENVIRONMENT": "prod"})

        assert exc_info.value.env_var_name == "APP_DB_ENVIRONMENT"

    def test_nested_prefix_outside_the_root_prefix_is_in_scope(self) -> None:
        """The candidate scope is the union of every prefix in the tree."""

        class Nested(DotEnvConfig):
            env_prefix = "DB_"
            host: str = Field(default="localhost")

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            db: Nested = Field(default_factory=Nested)

        assert Root.load_from_dict({"DB_HOST": "db.internal"}).db.host == "db.internal"

        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load_from_dict({"DB_TYPO": "1"})

        assert exc_info.value.env_var_name == "DB_TYPO"

    def test_key_outside_the_prefix_scope_is_ignored(self) -> None:
        config_cls = _simple_config(policy="forbid")

        assert config_cls.load_from_dict({"APP_PORT": "2", "UNRELATED": "x"}).port == 2

    def test_dotfile_keys_are_inspected_when_the_process_env_wins(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        config_cls = _simple_config(policy="forbid")
        (tmp_path / ".env").write_text("APP_PORT=1111\nAPP_TYPO=1\n")
        monkeypatch.setenv("APP_PORT", "2222")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(env_dir=tmp_path)

        assert exc_info.value.env_var_name == "APP_TYPO"

    def test_process_env_keys_are_inspected_when_dotfiles_win(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        config_cls = _simple_config(policy="forbid")
        (tmp_path / ".env").write_text("APP_PORT=1111\n")
        monkeypatch.setenv("APP_TYPO", "1")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(env_dir=tmp_path, override=True)

        assert exc_info.value.env_var_name == "APP_TYPO"

    def test_read_environ_false_ignores_process_env_unknowns(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        config_cls = _simple_config(policy="forbid")
        (tmp_path / ".env").write_text("APP_PORT=1111\n")
        monkeypatch.setenv("APP_TYPO", "1")

        assert config_cls.load(env_dir=tmp_path, read_environ=False).port == 1111

    def test_interpolation_helper_in_prefix_scope_is_reported(self, tmp_path: Path) -> None:
        """A ``${VAR}`` helper inside the checked prefix is not a declared field input."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            url: str = Field(default="${APP_BASE_URL}/api")

        (tmp_path / ".env").write_text("APP_BASE_URL=https://example.com\n")

        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load(env_dir=tmp_path, read_environ=False)

        assert exc_info.value.env_var_name == "APP_BASE_URL"

    def test_dict_load_only_inspects_the_dict(self, monkeypatch) -> None:
        config_cls = _simple_config(policy="forbid")
        monkeypatch.setenv("APP_TYPO", "1")

        assert config_cls.load_from_dict({"APP_PORT": "2"}).port == 2


class TestCaseFoldedPrefixScope:
    """A key whose case differs from a declared prefix is still checked."""

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_environment_load_reports_case_mismatched_keys(
        self,
        policy: Literal["warn", "forbid"],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _case_folded_config(policy)
        monkeypatch.setenv("APP_PORT", "9000")
        monkeypatch.setenv("app_port", "9001")
        monkeypatch.setenv("App_Host", "db.internal")

        if policy == "forbid":
            with pytest.raises(MultipleValidationErrors) as exc_info:
                config_cls.load(read_dotfiles=False)

            errors = exc_info.value.errors
            assert [error.env_var_name for error in errors] == [
                "App_Host",
                "app_port",
            ]
            assert [
                error.suggestions for error in errors if isinstance(error, UnknownFieldError)
            ] == [
                ("APP_HOST",),
                ("APP_PORT",),
            ]
        else:
            with caplog.at_level("WARNING", logger="dotenvmodel"):
                config = config_cls.load(read_dotfiles=False)

            message = " ".join(record.getMessage() for record in caplog.records)
            assert (
                "in scope: App_Host (did you mean: APP_HOST?), app_port (did you mean: APP_PORT?)."
            ) in message
            assert config.port == 9000

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_reload_reports_a_case_mismatched_key(
        self,
        policy: Literal["warn", "forbid"],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _case_folded_config(policy)
        config = config_cls.load(read_dotfiles=False)
        monkeypatch.setenv("app_port", "9001")

        if policy == "forbid":
            with pytest.raises(UnknownFieldError) as exc_info:
                config.reload()

            assert exc_info.value.env_var_name == "app_port"
        else:
            with caplog.at_level("WARNING", logger="dotenvmodel"):
                config.reload()

            message = " ".join(record.getMessage() for record in caplog.records)
            assert "app_port (did you mean: APP_PORT?)" in message

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_dict_load_reports_a_case_mismatched_key(
        self, policy: Literal["warn", "forbid"], caplog: pytest.LogCaptureFixture
    ) -> None:
        config_cls = _case_folded_config(policy)
        payload = {"APP_PORT": "9000", "app_port": "9001"}

        if policy == "forbid":
            with pytest.raises(UnknownFieldError) as exc_info:
                config_cls.load_from_dict(payload)

            assert exc_info.value.env_var_name == "app_port"
        else:
            with caplog.at_level("WARNING", logger="dotenvmodel"):
                config = config_cls.load_from_dict(payload)

            message = " ".join(record.getMessage() for record in caplog.records)
            assert "app_port (did you mean: APP_PORT?)" in message
            assert config.port == 9000

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_dotenv_scoped_load_reports_a_case_mismatched_dotfile_key(
        self,
        policy: Literal["warn", "forbid"],
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _case_folded_config(policy, scope="dotenv")
        (tmp_path / ".env").write_text("APP_PORT=9000\nApp_Host=db.internal\n")

        if policy == "forbid":
            with pytest.raises(UnknownFieldError) as exc_info:
                config_cls.load(env_dir=tmp_path)

            assert exc_info.value.env_var_name == "App_Host"
        else:
            with caplog.at_level("WARNING", logger="dotenvmodel"):
                config_cls.load(env_dir=tmp_path)

            assert "App_Host" in " ".join(record.getMessage() for record in caplog.records)

    def test_prefix_exemption_ties_a_case_mismatched_declared_prefix(self) -> None:
        """The literal ``http_`` entry ties a declared ``HTTP_`` namespace."""

        class Config(DotEnvConfig):
            env_prefix = "HTTP_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"http_"})
            port: int = Field(default=1)

        config = Config.load_from_dict({"HTTP_PORT": "2", "http_proxy": "http://proxy"})

        assert config.port == 2

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_broader_exemption_still_loses_to_a_more_specific_section(
        self, policy: Literal["warn", "forbid"], caplog: pytest.LogCaptureFixture
    ) -> None:
        config_cls = _cloud_tree(policy, frozenset({"CLOUD_"}))

        if policy == "forbid":
            with pytest.raises(UnknownFieldError) as exc_info:
                config_cls.load_from_dict({"CLOUD_ai_typo": "1"})

            assert exc_info.value.env_var_name == "CLOUD_ai_typo"
        else:
            with caplog.at_level("WARNING", logger="dotenvmodel"):
                config_cls.load_from_dict({"CLOUD_ai_typo": "1"})

            assert "CLOUD_ai_typo" in " ".join(record.getMessage() for record in caplog.records)

    def test_exact_exemption_stays_case_sensitive(self) -> None:
        config_cls = _allowlisted_config("forbid")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({"APP_legacy_flag": "on"})

        assert exc_info.value.env_var_name == "APP_legacy_flag"


class TestWindowsEnvironSpellingParity:
    """Windows uppercases real ``os.environ`` keys, so the scan reads them as ``load()`` does."""

    def test_uppercased_ambient_key_is_recognized_for_a_mixed_case_tree(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An OS-uppercased key is not reported unknown for its declared spelling.

        The simulation cannot reproduce Windows' case-insensitive value read, so
        the field keeps its default here; the unknown-key classification is what
        is under test.
        """
        config_cls = _mixed_case_prefix_config()
        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_HOST", "db.internal")

        config = config_cls.load(read_dotfiles=False)

        assert config.host == "localhost"

    def test_uppercased_dotfile_key_is_still_reported_when_the_env_holds_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The Windows mapping is for the real process environment only."""
        config_cls = _mixed_case_prefix_config()
        (tmp_path / ".env").write_text("APP_HOST=from-file\n")
        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_HOST", "db.internal")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(env_dir=tmp_path)

        assert exc_info.value.env_var_name == "APP_HOST"

    def test_uppercased_ambient_key_is_reported_off_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """POSIX ``os.environ`` is case-sensitive, so the spelling is a real typo."""
        config_cls = _mixed_case_prefix_config()
        monkeypatch.setenv("APP_HOST", "db.internal")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(read_dotfiles=False)

        assert exc_info.value.env_var_name == "APP_HOST"

    def test_dict_load_reports_an_uppercased_key_the_env_holds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A dict load's own keys are case-sensitive, so the process env cannot excuse one."""
        config_cls = _mixed_case_prefix_config()
        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_HOST", "db.internal")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({"APP_HOST": "from-dict"})

        assert exc_info.value.env_var_name == "APP_HOST"

    def test_uppercase_tree_still_reports_an_ambient_typo(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A tree with no mixed-case spelling has nothing to map."""
        config_cls = _case_folded_config()
        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_TYPO", "1")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(read_dotfiles=False)

        assert exc_info.value.env_var_name == "APP_TYPO"


class TestPrefixRequirement:
    def test_strict_policy_without_prefix_is_rejected_before_dotfile_io(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)

        monkeypatch.setenv("PORT", "hunter2")
        with pytest.raises(ValueError, match="no env_prefix") as exc_info:
            Strict.load(env_dir=tmp_path / "missing")

        message = str(exc_info.value)
        assert "Strict" in message
        assert "extra_policy='forbid'" in message
        assert "env_prefix" in message
        assert "read_environ=True" in message
        assert "hunter2" not in message

    def test_strict_policy_without_prefix_is_rejected_by_reload(self) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)

        config = Strict.load_from_dict({}, validate=False)

        with pytest.raises(ValueError, match="env_prefix") as exc_info:
            config.reload(read_dotfiles=False, read_environ=True)

        assert "extra_policy_scope='dotenv'" in str(exc_info.value)

    def test_dotfile_only_load_needs_no_prefix(self, tmp_path: Path) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)

        (tmp_path / ".env").write_text("PORT=5\n")

        assert Strict.load(env_dir=tmp_path, read_environ=False).port == 5

    def test_unprefixed_dotfile_load_still_reports_unknown_keys(self, tmp_path: Path) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)

        (tmp_path / ".env").write_text("PORT=5\nBOGUS=1\n")

        with pytest.raises(UnknownFieldError) as exc_info:
            Strict.load(env_dir=tmp_path, read_environ=False)

        assert exc_info.value.env_var_name == "BOGUS"

    def test_strict_policy_without_prefix_suggests_the_dotenv_scope(self) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)

        with pytest.raises(ValueError, match="no env_prefix") as exc_info:
            Strict.load(read_dotfiles=False)

        assert "extra_policy_scope='dotenv'" in str(exc_info.value)

    def test_unprefixed_leaf_rejection_suggests_the_dotenv_scope(self) -> None:
        config_cls = _unprefixed_leaf_root("warn")

        with pytest.raises(ValueError, match="prefix scope") as exc_info:
            config_cls.load(read_dotfiles=False)

        assert "extra_policy_scope='dotenv'" in str(exc_info.value)

    def test_strict_mixin_base_may_omit_the_prefix(self) -> None:
        class StrictBase(DotEnvConfig):
            extra_policy = "forbid"

        class App(StrictBase):
            env_prefix = "APP_"
            port: int = Field(default=1)

        assert App.load_from_dict({"APP_PORT": "2"}).port == 2

    def test_dict_load_without_prefix_loads_and_interpolates_from_environ(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)
            url: str = Field(default="${DOTENVMODEL_TEST_BASE}/api")

        monkeypatch.setenv("DOTENVMODEL_TEST_BASE", "https://example.com")
        monkeypatch.setenv("DOTENVMODEL_AMBIENT_UNRELATED", "ignored")

        config = Strict.load_from_dict({"PORT": "2"})

        assert config.port == 2
        assert config.url == "https://example.com/api"

    def test_dict_load_without_prefix_enforces_warn_policy(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "warn"
            port: int = Field(default=1)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = Strict.load_from_dict({"PORT": "2", "BOGUS": "secret-val"})

        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert config.port == 2
        assert len(warnings) == 1
        assert "BOGUS" in warnings[0].getMessage()
        assert "secret-val" not in warnings[0].getMessage()

    def test_dict_load_without_prefix_enforces_forbid_policy(self) -> None:
        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            port: int = Field(default=1)

        with pytest.raises(UnknownFieldError) as exc_info:
            Strict.load_from_dict({"PORT": "2", "BOGUS": "secret-val"})

        assert exc_info.value.env_var_name == "BOGUS"
        assert "secret-val" not in str(exc_info.value)


class TestEmptyPrefixContainer:
    """An empty-prefix root is valid when prefixed child sections hold every leaf."""

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_loads_through_the_child_prefixes(
        self,
        policy: Literal["warn", "forbid"],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _empty_prefix_container(policy)
        monkeypatch.setenv("DB_HOST", "db.internal")
        monkeypatch.setenv("CACHE_TTL", "30")
        monkeypatch.setenv("UNRELATED_AMBIENT", "ignored")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load(read_dotfiles=False)

        assert config.db.host == "db.internal"
        assert config.cache.ttl == 30
        assert caplog.records == []

    def test_warn_reports_one_sorted_values_free_warning(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        config_cls = _empty_prefix_container("warn")
        monkeypatch.setenv("DB_PROT", "hunter2")
        monkeypatch.setenv("CACHE_TTLX", "hunter3")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config_cls.load(read_dotfiles=False)

        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert message.index("CACHE_TTLX") < message.index("DB_PROT")
        assert "hunter2" not in message
        assert "hunter3" not in message

    def test_forbid_reports_a_child_prefix_typo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config_cls = _empty_prefix_container("forbid")
        monkeypatch.setenv("DB_PROT", "1")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(read_dotfiles=False)

        assert exc_info.value.env_var_name == "DB_PROT"

    def test_unknown_keys_aggregate_with_child_field_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_cls = _empty_prefix_container("forbid")
        monkeypatch.setenv("DB_PORT", "99999")
        monkeypatch.setenv("DB_TYPO", "1")

        with pytest.raises(MultipleValidationErrors) as exc_info:
            config_cls.load(read_dotfiles=False)

        errors = exc_info.value.errors
        assert [e.env_var_name for e in errors if isinstance(e, UnknownFieldError)] == ["DB_TYPO"]
        assert any(isinstance(e, ConstraintViolationError) for e in errors)


class TestEmptyPrefixNestedContainers:
    def test_nested_empty_prefix_containers_reach_the_prefixed_child(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Mid(DotEnvConfig):
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "forbid"
            mid: Mid = Field(default_factory=Mid)

        monkeypatch.setenv("DB_HOST", "db.internal")
        assert Root.load(read_dotfiles=False).mid.db.host == "db.internal"

        monkeypatch.setenv("DB_TYPO", "1")
        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load(read_dotfiles=False)

        assert exc_info.value.env_var_name == "DB_TYPO"

    def test_unprefixed_leaf_on_an_intermediate_container_is_rejected(self) -> None:
        class Mid(DotEnvConfig):
            timeout: int = Field(default=5)
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "forbid"
            mid: Mid = Field(default_factory=Mid)

        with pytest.raises(ValueError, match="prefix scope") as exc_info:
            Root.load(read_dotfiles=False)

        assert "mid.timeout" in str(exc_info.value)

    def test_prefixed_intermediate_does_not_scope_a_deeper_unprefixed_leaf(self) -> None:
        class Inner(DotEnvConfig):
            timeout: int = Field(default=5)

        class Mid(DotEnvConfig):
            env_prefix = "MID_"
            inner: Inner = Field(default_factory=Inner)

        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "forbid"
            mid: Mid = Field(default_factory=Mid)

        with pytest.raises(ValueError, match="prefix scope") as exc_info:
            Root.load(read_dotfiles=False)

        assert "for them: mid.inner.timeout." in str(exc_info.value)


class TestEmptyPrefixUnprefixedLeaves:
    def test_direct_unprefixed_leaf_is_named_without_values_before_dotfile_io(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        config_cls = _unprefixed_leaf_root("forbid")

        monkeypatch.setenv("DEBUG", "hunter2")
        with pytest.raises(ValueError, match="prefix scope") as exc_info:
            config_cls.load(env_dir=tmp_path / "missing")

        message = str(exc_info.value)
        assert "debug" in message
        assert "Root" in message
        assert "extra_policy='forbid'" in message
        assert "env_prefix" in message
        assert "read_environ=True" in message
        assert "hunter2" not in message

    def test_every_unprefixed_name_is_listed_sorted(self) -> None:
        class Mid(DotEnvConfig):
            timeout: int = Field(default=5)

        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "forbid"
            debug: bool = Field(default=False)
            mid: Mid = Field(default_factory=Mid)
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        with pytest.raises(ValueError, match="prefix scope") as exc_info:
            Root.load(read_dotfiles=False)

        assert "for them: debug, mid.timeout." in str(exc_info.value)

    def test_inherited_unprefixed_leaf_is_rejected(self) -> None:
        class WithDebug(DotEnvConfig):
            debug: bool = Field(default=False)

        class Root(WithDebug):
            env_prefix = ""
            extra_policy = "forbid"
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        with pytest.raises(ValueError, match="prefix scope") as exc_info:
            Root.load(read_dotfiles=False)

        assert "debug" in str(exc_info.value)

    def test_empty_string_alias_counts_as_unprefixed(self) -> None:
        """`get_env_var_name` treats a falsy alias as no alias, so the field is unscoped."""

        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "forbid"
            legacy: str = Field(default="", alias="")
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        with pytest.raises(ValueError, match="prefix scope") as exc_info:
            Root.load(read_dotfiles=False)

        assert "legacy" in str(exc_info.value)

    def test_optional_prefixed_child_supplies_the_scope(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "forbid"
            db: _DatabaseSection | None = Field(default=None)
            cache: _CacheSection = Field(default_factory=_CacheSection)

        monkeypatch.delenv("DB_HOST", raising=False)
        monkeypatch.delenv("DB_PORT", raising=False)
        config = Root.load(read_dotfiles=False)

        # Both leaves live under a prefixed section, so the empty-prefix root
        # has a scope and the absent optional section resolves to None.
        assert config.db is None
        assert config.cache.ttl == 60


class TestEmptyPrefixWithoutAnyScope:
    def test_completely_empty_root_is_rejected(self) -> None:
        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "warn"

        with pytest.raises(ValueError, match="no env_prefix"):
            Root.load(read_dotfiles=False)

    def test_alias_only_root_without_prefixed_children_is_rejected(self) -> None:
        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "forbid"
            flag: str = Field(default="", alias="EXPLICIT_FLAG")

        with pytest.raises(ValueError, match="no env_prefix"):
            Root.load(read_dotfiles=False)


class TestEmptyPrefixFieldlessChild:
    def test_fieldless_prefixed_child_supplies_the_scope(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Empty(DotEnvConfig):
            env_prefix = "EMPTY_"

        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "forbid"
            empty: Empty = Field(default_factory=Empty)

        assert isinstance(Root.load(read_dotfiles=False).empty, Empty)

        monkeypatch.setenv("EMPTY_TYPO", "1")
        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load(read_dotfiles=False)

        assert exc_info.value.env_var_name == "EMPTY_TYPO"


class TestEmptyPrefixAliasedLeaves:
    def test_aliased_leaves_alongside_a_prefixed_child_are_in_scope(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "forbid"
            flag: str = Field(default="", alias="EXPLICIT_FLAG")
            legacy: str = Field(default="", alias="DB_LEGACY")
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        monkeypatch.setenv("EXPLICIT_FLAG", "on")
        monkeypatch.setenv("DB_LEGACY", "old")
        config = Root.load(read_dotfiles=False)

        assert config.flag == "on"
        assert config.legacy == "old"

        monkeypatch.setenv("DB_TYPO", "1")
        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load(read_dotfiles=False)

        assert exc_info.value.env_var_name == "DB_TYPO"

    def test_fallback_alias_lists_scope_a_leaf_like_a_single_alias(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "forbid"
            api_key: str = Field(default="", alias=["NEW_KEY", "OLD_KEY"])
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        monkeypatch.delenv("NEW_KEY", raising=False)
        monkeypatch.setenv("OLD_KEY", "legacy")
        config = Root.load(read_dotfiles=False)

        assert config.api_key == "legacy"

        monkeypatch.setenv("DB_TYPO", "1")
        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load(read_dotfiles=False)

        assert exc_info.value.env_var_name == "DB_TYPO"


class TestEmptyPrefixCyclicConfig:
    def test_cycle_raises_before_dotfile_io(self, tmp_path: Path) -> None:
        # A missing env_dir would raise FileNotFoundError if any dotfile I/O
        # ran first; the cyclic ValueError proves the scope check fails fast.
        with pytest.raises(
            ValueError,
            match=(
                r"cyclic nested configuration: "
                r"_UnprefixedCyclicRoot -> _CyclicSection -> _UnprefixedCyclicRoot"
            ),
        ):
            _UnprefixedCyclicRoot.load(env_dir=tmp_path / "missing")

    def test_cycle_raises_before_dotfile_io_under_a_dotenv_scope(self, tmp_path: Path) -> None:
        # The dotenv scope still walks the tree for the unknown-key scan, so a
        # cyclic schema fails fast before any dotfile I/O.
        with pytest.raises(
            ValueError,
            match=(
                r"cyclic nested configuration: "
                r"_DotenvScopedCyclicRoot -> _ScopedCyclicSection -> "
                r"_DotenvScopedCyclicRoot"
            ),
        ):
            _DotenvScopedCyclicRoot.load(env_dir=tmp_path / "missing")

    @pytest.mark.parametrize(
        "config_cls",
        [_UnprefixedCyclicRoot, _DotenvScopedCyclicRoot],
        ids=["all", "dotenv"],
    )
    def test_cycle_raises_before_dotfile_io_without_reading_environ(
        self, config_cls: type[DotEnvConfig], tmp_path: Path
    ) -> None:
        with pytest.raises(ValueError, match="cyclic nested configuration"):
            config_cls.load(env_dir=tmp_path / "missing", read_environ=False)


class TestEmptyPrefixSelector:
    def test_selector_variable_matching_a_child_prefix_is_recognized(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Root(DotEnvConfig):
            env_prefix = ""
            env_selector_var = "DB_ENV"
            extra_policy = "forbid"
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        monkeypatch.setenv("DB_ENV", "prod")
        config = Root.load(read_dotfiles=False)

        assert config.loaded_with().env == "prod"


class TestEmptyPrefixIgnoredVars:
    def test_root_and_child_allowlists_both_exempt_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Database(DotEnvConfig):
            env_prefix = "DB_"
            extra_ignored_vars = frozenset({"DB_RUNTIME_FLAG"})
            host: str = Field(default="localhost")

        class Root(DotEnvConfig):
            env_prefix = ""
            extra_policy = "forbid"
            extra_ignored_vars = frozenset({"DB_ROOT_RUNTIME_FLAG"})
            db: Database = Field(default_factory=Database)

        monkeypatch.setenv("DB_RUNTIME_FLAG", "on")
        monkeypatch.setenv("DB_ROOT_RUNTIME_FLAG", "on")

        assert Root.load(read_dotfiles=False).db.host == "localhost"


class TestEmptyPrefixEntryPoints:
    @pytest.mark.parametrize(
        ("override", "typo_in_dotfile"),
        [(False, True), (True, False)],
        ids=["process-env-wins", "dotfiles-win"],
    )
    def test_unknown_key_in_the_non_winning_layer_is_reported(
        self,
        override: bool,
        typo_in_dotfile: bool,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config_cls = _empty_prefix_container("forbid")
        dotfile = "DB_HOST=db.internal\n" + ("DB_TYPO=1\n" if typo_in_dotfile else "")
        (tmp_path / ".env").write_text(dotfile)
        if not typo_in_dotfile:
            monkeypatch.setenv("DB_TYPO", "1")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(env_dir=tmp_path, override=override)

        assert exc_info.value.env_var_name == "DB_TYPO"

    def test_warn_reports_a_dotfile_typo_once(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        config_cls = _empty_prefix_container("warn")
        (tmp_path / ".env").write_text("DB_HOST=db.internal\nCACHE_TYPO=1\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load(env_dir=tmp_path, read_environ=False)

        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert config.db.host == "db.internal"
        assert len(warnings) == 1
        assert "CACHE_TYPO" in warnings[0].getMessage()

    def test_reload_reports_a_new_unknown_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config_cls = _empty_prefix_container("forbid")
        config = config_cls.load(read_dotfiles=False)

        monkeypatch.setenv("DB_TYPO", "1")
        with pytest.raises(UnknownFieldError) as exc_info:
            config.reload()

        assert exc_info.value.env_var_name == "DB_TYPO"

    def test_reload_rejects_an_unprefixed_leaf(self) -> None:
        config_cls = _unprefixed_leaf_root("forbid")

        instance = config_cls.load_from_dict({}, validate=False)
        with pytest.raises(ValueError, match="prefix scope") as exc_info:
            instance.reload(read_dotfiles=False)

        assert "debug" in str(exc_info.value)

    def test_reload_preserves_read_environ_false_without_prefix_scope(self, tmp_path: Path) -> None:
        config_cls = _unprefixed_leaf_root("forbid")
        dotenv_path = tmp_path / ".env"
        dotenv_path.write_text("DEBUG=true\nDB_HOST=first\n")

        config = config_cls.load(env_dir=tmp_path, read_environ=False)
        assert config.debug is True
        assert config.db.host == "first"

        dotenv_path.write_text("DEBUG=false\nDB_HOST=second\n")
        config.reload()

        assert config.debug is False
        assert config.db.host == "second"
        assert config.loaded_with().read_environ is False

    def test_cold_cached_loads_a_valid_container(self) -> None:
        config_cls = _empty_prefix_container("forbid")

        config = config_cls.cached(read_dotfiles=False)

        assert config is config_cls.cached()

    def test_cold_cached_does_not_cache_an_unprefixed_leaf_root(self) -> None:
        config_cls = _unprefixed_leaf_root("forbid")

        with pytest.raises(ValueError, match="prefix scope"):
            config_cls.cached(read_dotfiles=False)

        assert not config_cls.is_cached()

    def test_dict_load_skips_prefix_scope_validation(self) -> None:
        config_cls = _unprefixed_leaf_root("forbid")

        config = config_cls.load_from_dict({"DEBUG": "true", "DB_HOST": "db.internal"})

        assert config.debug is True
        assert config.db.host == "db.internal"


class TestExtraPolicyScope:
    """`extra_policy_scope="dotenv"` checks dotfiles and leaves values intact."""

    def test_ambient_keys_are_not_scanned_while_dotfile_typos_are(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_cls = _dotenv_scoped_config("forbid")
        monkeypatch.setenv("PORT_TYPO", "1")
        monkeypatch.setenv("AMBIENT_ONLY", "1")
        (tmp_path / ".env").write_text("PORT=9000\nURL_TYPO=1\n")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(env_dir=tmp_path)

        # Only the dotfile key is reported: the ambient typos are out of scope.
        assert exc_info.value.env_var_name == "URL_TYPO"

    def test_warn_reports_a_dotfile_typo_by_name_only(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _dotenv_scoped_config("warn")
        monkeypatch.setenv("AMBIENT_ONLY", "ambient-secret")
        (tmp_path / ".env").write_text("PORT=9000\nPORT_TYPO=dotfile-secret\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load(env_dir=tmp_path)

        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "PORT_TYPO" in message
        assert "dotfile-secret" not in message
        assert "AMBIENT_ONLY" not in message
        assert config.port == 9000

    def test_process_environment_still_supplies_values_and_interpolation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_cls = _dotenv_scoped_config("forbid")
        monkeypatch.setenv("AMBIENT_ONLY", "1")
        monkeypatch.setenv("PORT", "9100")
        monkeypatch.setenv("BASE", "https://example.com")

        config = config_cls.load(env_dir=tmp_path)

        assert config.port == 9100
        assert config.url == "https://example.com/api"
        assert config.field_sources["port"] == "environ"

    @pytest.mark.parametrize(
        ("override", "expected_port", "expected_source"),
        [(False, 9100, "environ"), (True, 9000, "dotenv")],
        ids=["process-env-wins", "dotfiles-win"],
    )
    def test_override_keeps_its_precedence(
        self,
        override: bool,
        expected_port: int,
        expected_source: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config_cls = _dotenv_scoped_config("forbid")
        monkeypatch.setenv("PORT", "9100")
        (tmp_path / ".env").write_text("PORT=9000\n")

        config = config_cls.load(env_dir=tmp_path, override=override)

        assert config.port == expected_port
        assert config.field_sources["port"] == expected_source

    def test_read_dotfiles_false_is_a_clean_no_op(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _dotenv_scoped_config("forbid")
        monkeypatch.setenv("PORT_TYPO", "1")

        # A missing base directory proves the load never probes the disk.
        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load(env_dir=tmp_path / "missing", read_dotfiles=False)

        assert config.port == 8000
        assert caplog.records == []

    @pytest.mark.parametrize("scope", ["all", "dotenv"], ids=["all", "dotenv"])
    def test_dict_load_checks_the_callers_keys_under_either_scope(
        self, scope: Literal["all", "dotenv"]
    ) -> None:
        class Config(DotEnvConfig):
            extra_policy = "forbid"
            extra_policy_scope = scope
            port: int = Field(default=1)

        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load_from_dict({"PORT": "2", "TYPO": "1"})

        assert exc_info.value.env_var_name == "TYPO"
        assert Config.load_from_dict({"PORT": "2", "TYPO": "1"}, validate=False).port == 2

    @pytest.mark.parametrize("typo", ["DEBG", "DB_TYPO"], ids=["bare", "prefixed-child"])
    def test_mixed_root_reports_bare_and_child_dotfile_typos(
        self, typo: str, tmp_path: Path
    ) -> None:
        class Root(DotEnvConfig):
            extra_policy = "forbid"
            extra_policy_scope = "dotenv"
            debug: bool = Field(default=False)
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        (tmp_path / ".env").write_text(f"{typo}=1\n")

        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load(env_dir=tmp_path)

        assert exc_info.value.env_var_name == typo

    def test_mixed_root_reports_bare_and_child_dict_typos(self) -> None:
        class Root(DotEnvConfig):
            extra_policy = "forbid"
            extra_policy_scope = "dotenv"
            debug: bool = Field(default=False)
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        with pytest.raises(MultipleValidationErrors) as exc_info:
            Root.load_from_dict({"DEBG": "1", "DB_TYPO": "1"})

        assert [error.env_var_name for error in exc_info.value.errors] == ["DB_TYPO", "DEBG"]

    def test_mixed_root_reports_an_unrelated_dotfile_key(self, tmp_path: Path) -> None:
        """An unscoped mixed root reports even a name no declared prefix owns."""

        class Root(DotEnvConfig):
            extra_policy = "forbid"
            extra_policy_scope = "dotenv"
            debug: bool = Field(default=False)
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        (tmp_path / ".env").write_text("DB_HOST=db.internal\nUNRELATED=1\n")

        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load(env_dir=tmp_path)

        assert exc_info.value.env_var_name == "UNRELATED"

    def test_prefixed_root_stays_scoped(self, tmp_path: Path) -> None:
        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_policy_scope = "dotenv"
            port: int = Field(default=1)

        (tmp_path / ".env").write_text("APP_PORT=2\nUNRELATED=1\n")

        assert Root.load(env_dir=tmp_path).port == 2

    def test_all_prefixed_container_stays_scoped(self, tmp_path: Path) -> None:
        class Root(DotEnvConfig):
            extra_policy = "forbid"
            extra_policy_scope = "dotenv"
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        (tmp_path / ".env").write_text("DB_HOST=db.internal\nUNRELATED=1\n")

        assert Root.load(env_dir=tmp_path).db.host == "db.internal"

    def test_nested_section_scope_is_inert_until_loaded_directly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Child(DotEnvConfig):
            env_prefix = "APP_CHILD_"
            extra_policy = "forbid"
            extra_policy_scope = "dotenv"
            port: int = Field(default=1)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            child: Child = Field(default_factory=Child)

        monkeypatch.setenv("APP_CHILD_TYPO", "1")
        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load(read_dotfiles=False)

        # The root's default "all" scope governs the whole tree, so the
        # nested class's setting did not narrow this load.
        assert exc_info.value.env_var_name == "APP_CHILD_TYPO"

        # Loaded directly, the child's own dotenv-only scope governs it.
        assert Child.load(read_dotfiles=False).port == 1


class TestPrefixedRootRegression:
    def test_prefixed_root_with_an_unprefixed_nested_child_is_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Nested(DotEnvConfig):
            port: int = Field(default=1)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            nested: Nested = Field(default_factory=Nested)

        monkeypatch.setenv("PORT", "2")
        assert Root.load(read_dotfiles=False).nested.port == 2

        monkeypatch.setenv("APP_TYPO", "1")
        with pytest.raises(UnknownFieldError) as exc_info:
            Root.load(read_dotfiles=False)

        assert exc_info.value.env_var_name == "APP_TYPO"


class TestPolicyClassSetting:
    def test_not_discovered_as_a_field(self) -> None:
        class Config(DotEnvConfig):
            extra_policy = "warn"
            port: int = Field(default=1)

        assert "extra_policy" not in Config.get_fields()

    def test_invalid_value_rejected_at_class_definition(self) -> None:
        with pytest.raises(TypeError, match="extra_policy"):
            # Deliberately invalid value: exercises the class-definition guard.
            class Config(DotEnvConfig):
                extra_policy: str = "forbide"  # pyright: ignore[reportIncompatibleVariableOverride]  # ty: ignore[incompatible-attribute-override]
                port: int = Field(default=1)

    @pytest.mark.parametrize("declared", [[], {}], ids=["list", "dict"])
    def test_unhashable_value_rejected_at_class_definition(self, declared: object) -> None:
        """An unhashable value fails cleanly instead of at some later comparison."""
        with pytest.raises(TypeError, match="extra_policy must be"):
            # Deliberately invalid value: exercises the class-definition guard.
            class Config(DotEnvConfig):
                extra_policy = declared  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]

    def test_invalid_value_from_a_plain_mixin_is_rejected(self) -> None:
        """A reused policy mixin must not bypass the declaration check."""

        class InvalidPolicy:
            extra_policy = "forbide"

        with pytest.raises(TypeError, match="extra_policy must be"):

            class Config(InvalidPolicy, DotEnvConfig):
                port: int = Field(default=1)

    def test_invalid_value_from_a_mixin_is_rejected_under_the_ignore_policy(self) -> None:
        """Validation is policy-independent: an ignored scan still rejects typos."""

        class InvalidPolicy:
            extra_policy = []  # noqa: RUF012  # Deliberately unhashable value: exercises the class-definition guard.

        with pytest.raises(TypeError, match="extra_policy must be"):

            class Config(InvalidPolicy, DotEnvConfig):
                pass

    def test_inherited_by_subclass(self) -> None:
        class Base(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"

        class Child(Base):
            port: int = Field(default=1)

        with pytest.raises(UnknownFieldError):
            Child.load_from_dict({"APP_TYPO": "1"})


class TestExtraPolicyScopeDeclaration:
    """The ``extra_policy_scope`` declaration is validated at class definition."""

    @pytest.mark.parametrize(
        "declared",
        ["ambient", "ALL", "", [], {}],
        ids=["unknown", "wrong-case", "empty", "list", "dict"],
    )
    def test_invalid_value_rejected_at_class_definition(self, declared: object) -> None:
        """Only ``"all"`` and ``"dotenv"`` are accepted, under any policy."""
        with pytest.raises(TypeError, match="extra_policy_scope must be"):
            # Deliberately invalid values: exercise the class-definition guard.
            class Config(DotEnvConfig):
                extra_policy_scope = declared  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]

    def test_invalid_value_from_a_plain_mixin_is_rejected(self) -> None:
        """A reused mixin must not bypass the declaration check."""

        class InvalidScope:
            extra_policy_scope = "ambient"

        with pytest.raises(TypeError, match="extra_policy_scope must be"):

            class Config(InvalidScope, DotEnvConfig):
                pass

    def test_invalid_value_is_rejected_under_the_ignore_policy(self) -> None:
        with pytest.raises(TypeError, match="extra_policy_scope must be"):
            # Deliberately invalid value under a policy that never scans.
            class Config(DotEnvConfig):
                extra_policy = "ignore"
                extra_policy_scope = "ambient"  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]

    def test_valid_value_is_not_discovered_as_a_field(self) -> None:
        class Config(DotEnvConfig):
            extra_policy_scope = "dotenv"
            port: int = Field(default=1)

        assert Config.extra_policy_scope == "dotenv"
        assert "extra_policy_scope" not in Config.get_fields()

    def test_base_default_is_all(self) -> None:
        assert DotEnvConfig.extra_policy_scope == "all"


class TestIgnoredVarsAllowlist:
    """The class-level ``extra_ignored_vars`` exemption from the unknown-key scan."""

    @pytest.mark.parametrize(
        "policy",
        ["warn", "forbid"],
        ids=["warn", "forbid"],
    )
    def test_allowlisted_key_is_not_reported_from_the_environment(
        self,
        policy: Literal["warn", "forbid"],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = policy
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
            port: int = Field(default=1)

        monkeypatch.setenv("APP_LEGACY_FLAG", "on")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = Config.load(read_dotfiles=False)

        assert config.port == 1
        assert caplog.records == []

    def test_allowlisted_dotfile_interpolation_helper_is_not_reported(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_vars = frozenset({"APP_BASE_URL"})
            url: str = Field(default="${APP_BASE_URL}/api")

        (tmp_path / ".env").write_text("APP_BASE_URL=https://example.com\n")

        config = Config.load(env_dir=tmp_path, read_environ=False)

        assert config.url == "https://example.com/api"

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_allowlisted_key_is_not_reported_from_a_dict(
        self, policy: Literal["warn", "forbid"], caplog: pytest.LogCaptureFixture
    ) -> None:
        config_cls = _allowlisted_config(policy)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load_from_dict({"APP_PORT": "2", "APP_LEGACY_FLAG": "on"})

        assert config.port == 2
        assert caplog.records == []

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_allowlist_survives_a_reload(
        self,
        policy: Literal["warn", "forbid"],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _allowlisted_config(policy)
        config = config_cls.load(read_dotfiles=False)
        monkeypatch.setenv("APP_LEGACY_FLAG", "on")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            reloaded = config.reload()

        assert reloaded.port == 1
        assert caplog.records == []

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_allowlist_applies_to_a_cached_load(
        self,
        policy: Literal["warn", "forbid"],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _allowlisted_config(policy)
        monkeypatch.setenv("APP_LEGACY_FLAG", "on")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.cached(read_dotfiles=False)

        assert config.port == 1
        assert caplog.records == []

    @pytest.mark.parametrize(
        "unknown_name",
        ["APP_legacy_flag", "APP_LEGACY", "APP_LEGACY_FLAGS"],
        ids=["case-mismatch", "partial-prefix-tail", "partial-longer-tail"],
    )
    def test_near_miss_names_are_still_reported(self, unknown_name: str) -> None:
        """Matching is exact, full, and case-sensitive — no globs or case folding."""
        config_cls = _allowlisted_config("forbid")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({unknown_name: "on"})

        assert exc_info.value.env_var_name == unknown_name

    @pytest.mark.parametrize(
        "entry",
        [" APP_LEGACY_FLAG ", "LEGACY_FLAG", "APP_legacy_flag", "APP_*"],
        ids=["surrounding-whitespace", "prefix-less", "mixed-case", "glob"],
    )
    def test_entries_are_not_normalized(self, entry: str) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_vars = frozenset({entry})
            port: int = Field(default=1)

        assert Config.extra_ignored_vars == frozenset({entry})
        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load_from_dict({"APP_LEGACY_FLAG": "on"})

        assert exc_info.value.env_var_name == "APP_LEGACY_FLAG"

    def test_declaration_is_not_discovered_as_a_field(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
            port: int = Field(default=1)

        assert Config.load_from_dict({"APP_LEGACY_FLAG": "on"}).port == 1
        assert "extra_ignored_vars" not in Config.get_fields()

    def test_not_discovered_as_a_field_or_rendered_in_docs(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
            port: int = Field(default=1)

        assert "extra_ignored_vars" not in Config.get_fields()
        for output in (
            Config.describe(output_format="table"),
            Config.describe(output_format="markdown"),
            Config.describe(output_format="json"),
            Config.describe(output_format="html"),
            Config.describe(output_format="dotenv"),
            Config.generate_env_example(),
        ):
            assert "extra_ignored_vars" not in output
            assert "APP_LEGACY_FLAG" not in output

    def test_harmless_entries_load_normally(self) -> None:
        """Entries outside the prefix, absent, or shadowing a real field are harmless."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_vars = frozenset({"UNRELATED", "APP_ABSENT", "APP_PORT"})
            port: int = Field(default=1)

        assert Config.load_from_dict({"APP_PORT": "2"}).port == 2

    def test_allowlist_does_not_supply_prefix_scope(self) -> None:
        """An allowlist exempts names from the scan; it never scopes the lookup."""

        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
            port: int = Field(default=1)

        with pytest.raises(ValueError, match="no env_prefix"):
            Strict.load(read_dotfiles=False)

    def test_forbid_error_mentions_the_allowlist_without_values(self) -> None:
        config_cls = _allowlisted_config("forbid")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({"APP_PROT": "hunter2"})

        message = str(exc_info.value)
        assert "extra_ignored_vars" in message
        assert "hunter2" not in message

    def test_warn_message_mentions_the_allowlist_without_values(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        config_cls = _allowlisted_config("warn")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config_cls.load_from_dict({"APP_PROT": "hunter2"})

        message = " ".join(record.getMessage() for record in caplog.records)
        assert "extra_ignored_vars" in message
        assert "hunter2" not in message


class TestIgnoredVarsInheritance:
    def test_inherited_when_omitted(self) -> None:
        class Base(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})

        class Child(Base):
            port: int = Field(default=1)

        assert Child.load_from_dict({"APP_LEGACY_FLAG": "on"}).port == 1

    def test_cleared_by_redeclaring_an_empty_frozenset(self) -> None:
        class Base(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})

        class Child(Base):
            extra_ignored_vars = frozenset()
            port: int = Field(default=1)

        with pytest.raises(UnknownFieldError) as exc_info:
            Child.load_from_dict({"APP_LEGACY_FLAG": "on"})

        assert exc_info.value.env_var_name == "APP_LEGACY_FLAG"

    def test_extended_by_union_with_the_base_allowlist(self) -> None:
        class Base(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})

        class Child(Base):
            extra_ignored_vars = Base.extra_ignored_vars | frozenset({"APP_RUNTIME_MODE"})
            port: int = Field(default=1)

        config = Child.load_from_dict({"APP_LEGACY_FLAG": "on", "APP_RUNTIME_MODE": "batch"})

        assert config.port == 1


class TestIgnoredVarsNestedTree:
    def test_nested_section_allowlist_reaches_the_root_scan(self) -> None:
        class Nested(DotEnvConfig):
            env_prefix = "APP_DB_"
            extra_ignored_vars = frozenset({"APP_DB_RUNTIME_FLAG"})
            host: str = Field(default="localhost")

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_vars = frozenset({"APP_RUNTIME_FLAG"})
            db: Nested = Field(default_factory=Nested)

        config = Root.load_from_dict(
            {
                "APP_RUNTIME_FLAG": "on",
                "APP_DB_RUNTIME_FLAG": "on",
                "APP_DB_HOST": "db",
            }
        )

        assert config.db.host == "db"

    def test_optional_nested_allowlist_joins_the_root_scan(self) -> None:
        """An optional section is walked, so its allowlist reaches the root scan."""

        class Nested(DotEnvConfig):
            env_prefix = "APP_NESTED_"
            extra_ignored_vars = frozenset({"APP_NESTED_RUNTIME_FLAG"})
            port: int = Field(default=1)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            nested: Nested | None = Field(default=None)

        config = Root.load_from_dict({"APP_NESTED_PORT": "2", "APP_NESTED_RUNTIME_FLAG": "on"})

        assert config.nested is not None
        assert config.nested.port == 2


class TestIgnoredVarsDeclaration:
    @pytest.mark.parametrize(
        "declared",
        [
            "APP_LEGACY_FLAG",
            b"APP_LEGACY_FLAG",
            bytearray(b"APP_LEGACY_FLAG"),
            {"APP_LEGACY_FLAG"},
            ["APP_LEGACY_FLAG"],
            ("APP_LEGACY_FLAG",),
            {"APP_LEGACY_FLAG": True},
            None,
        ],
        ids=["str", "bytes", "bytearray", "set", "list", "tuple", "dict", "none"],
    )
    def test_non_frozenset_container_is_rejected_at_class_definition(
        self, declared: object
    ) -> None:
        """The default policy is ``"ignore"``, so validation is policy-independent."""
        with pytest.raises(TypeError, match="extra_ignored_vars"):
            # Deliberately invalid values: exercise the class-definition guard.
            class Config(DotEnvConfig):
                extra_ignored_vars = declared  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]

    def test_generator_is_rejected_at_class_definition(self) -> None:
        with pytest.raises(TypeError, match="extra_ignored_vars"):
            # Deliberately invalid value: exercises the class-definition guard.
            class Config(DotEnvConfig):
                extra_ignored_vars = (name for name in ["APP_LEGACY_FLAG"])  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]

    def test_non_str_entry_is_rejected_at_class_definition(self) -> None:
        with pytest.raises(TypeError, match="entries must be str"):
            # Deliberately invalid value: exercises the class-definition guard.
            class Config(DotEnvConfig):
                extra_ignored_vars = frozenset({1})  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]

    @pytest.mark.parametrize(
        "entry",
        ["", "   ", "\t\n"],
        ids=["empty", "spaces", "tabs-newlines"],
    )
    def test_blank_entry_is_rejected_at_class_definition(self, entry: str) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            # Deliberately invalid value: exercises the class-definition guard.
            class Config(DotEnvConfig):
                extra_ignored_vars = frozenset({entry})

    def test_invalid_value_from_a_plain_mixin_is_rejected(self) -> None:
        """A reused mixin must not bypass the allowlist's declaration guard."""

        class InvalidIgnoredVars:
            extra_ignored_vars = ("APP_LEGACY_FLAG",)

        with pytest.raises(TypeError, match="extra_ignored_vars"):

            class Config(InvalidIgnoredVars, DotEnvConfig):
                pass

    def test_base_default_is_empty(self) -> None:
        assert DotEnvConfig.extra_ignored_vars == frozenset()


class TestIgnoredPrefixesAllowlist:
    """The class-level ``extra_ignored_prefixes`` exemption from the unknown-key scan."""

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_exempted_prefix_is_not_reported_from_the_environment(
        self,
        policy: Literal["warn", "forbid"],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _prefix_exempt_config(policy)

        monkeypatch.setenv("APP_OTEL_SERVICE_NAME", "checkout")
        monkeypatch.setenv("APP_FEATURE_NEW_CHECKOUT", "on")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load(read_dotfiles=False)

        assert config.port == 1
        assert caplog.records == []

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_exempted_prefix_is_not_reported_from_a_dict(
        self, policy: Literal["warn", "forbid"], caplog: pytest.LogCaptureFixture
    ) -> None:
        config_cls = _prefix_exempt_config(policy)

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load_from_dict(
                {"APP_PORT": "2", "APP_OTEL_SERVICE_NAME": "checkout"}
            )

        assert config.port == 2
        assert caplog.records == []

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_exempted_prefix_is_not_reported_from_a_dotfile(
        self,
        policy: Literal["warn", "forbid"],
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _prefix_exempt_config(policy)
        (tmp_path / ".env").write_text("APP_PORT=2\nAPP_OTEL_SERVICE_NAME=checkout\n")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.load(env_dir=tmp_path, read_environ=False)

        assert config.port == 2
        assert caplog.records == []

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_exempted_prefix_survives_a_reload(
        self,
        policy: Literal["warn", "forbid"],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _prefix_exempt_config(policy)
        config = config_cls.load(read_dotfiles=False)

        monkeypatch.setenv("APP_FEATURE_NEW_CHECKOUT", "on")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            reloaded = config.reload()

        assert reloaded.port == 1
        assert caplog.records == []

    @pytest.mark.parametrize("policy", ["warn", "forbid"], ids=["warn", "forbid"])
    def test_exempted_prefix_applies_to_a_cached_load(
        self,
        policy: Literal["warn", "forbid"],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config_cls = _prefix_exempt_config(policy)
        monkeypatch.setenv("APP_OTEL_SERVICE_NAME", "checkout")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config = config_cls.cached(read_dotfiles=False)

        assert config.port == 1
        assert caplog.records == []

    def test_a_prefix_equal_to_env_prefix_exempts_the_whole_namespace(self) -> None:
        """Matching is literal, so an entry that *is* the namespace exempts all of it."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"APP_"})
            port: int = Field(default=1)

        assert Config.load_from_dict({"APP_PORT": "2", "APP_TYPO": "1"}).port == 2

    @pytest.mark.parametrize(
        "candidate",
        [
            "APP_OTEL",
            "APP_OTELX_SERVICE_NAME",
            "APP_otel_SERVICE_NAME",
            "APP_OTELF_SERVICE_NAME",
        ],
        ids=["prefix-minus-separator", "extended-prefix", "case-mismatch", "one-char-off"],
    )
    def test_candidates_outside_the_literal_prefix_are_still_reported(self, candidate: str) -> None:
        """Exemption is a literal prefix match — no globbing, padding, or case folding."""
        config_cls = _prefix_exempt_config("forbid")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({candidate: "on"})

        assert exc_info.value.env_var_name == candidate

    @pytest.mark.parametrize(
        "entry",
        ["APP_OTEL*", " APP_OTEL_", "app_otel_"],
        ids=["glob", "surrounding-whitespace", "lowercase"],
    )
    def test_entries_are_not_normalized(self, entry: str) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({entry})
            port: int = Field(default=1)

        assert Config.extra_ignored_prefixes == frozenset({entry})
        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load_from_dict({"APP_OTEL_SERVICE_NAME": "on"})

        assert exc_info.value.env_var_name == "APP_OTEL_SERVICE_NAME"

    def test_nested_section_prefixes_join_the_root_scan(self) -> None:
        class Nested(DotEnvConfig):
            env_prefix = "APP_DB_"
            extra_ignored_prefixes = frozenset({"APP_DB_OTEL_"})
            host: str = Field(default="localhost")

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"APP_RUNTIME_"})
            db: Nested = Field(default_factory=Nested)

        config = Root.load_from_dict(
            {
                "APP_RUNTIME_FLAG": "on",
                "APP_DB_OTEL_TRACE": "on",
                "APP_DB_HOST": "db.internal",
            }
        )

        assert config.db.host == "db.internal"

    def test_a_nested_class_loaded_directly_uses_its_own_prefixes(self) -> None:
        class Nested(DotEnvConfig):
            env_prefix = "APP_DB_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"APP_DB_OTEL_"})
            host: str = Field(default="localhost")

        assert Nested.load_from_dict({"APP_DB_OTEL_TRACE": "on"}).host == "localhost"

    def test_optional_nested_prefixes_join_the_root_scan(self) -> None:
        """An optional section is walked, so its prefix exemptions reach the root scan."""

        class Nested(DotEnvConfig):
            env_prefix = "APP_NESTED_"
            extra_ignored_prefixes = frozenset({"APP_NESTED_OTEL_"})
            port: int = Field(default=1)

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            nested: Nested | None = Field(default=None)

        config = Root.load_from_dict({"APP_NESTED_PORT": "2", "APP_NESTED_OTEL_TRACE": "on"})

        assert config.nested is not None
        assert config.nested.port == 2

    def test_prefixes_do_not_supply_prefix_scope(self) -> None:
        """An exemption narrows the scan; it never declares a namespace to scan."""

        class Strict(DotEnvConfig):
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"APP_OTEL_"})
            port: int = Field(default=1)

        with pytest.raises(ValueError, match="no env_prefix"):
            Strict.load(read_dotfiles=False)

    def test_declaration_is_not_a_field_or_a_documented_surface(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_ignored_prefixes = frozenset({"APP_OTEL_"})
            port: int = Field(default=1)

        assert "extra_ignored_prefixes" not in Config.get_fields()
        assert [spec.env_var for spec in Config.iter_fields()] == ["APP_PORT"]
        assert Config.env_var_names() == frozenset({"APP_PORT"})
        assert Config.env_prefixes() == frozenset({"APP_"})
        for output in (
            Config.describe(output_format="table"),
            Config.describe(output_format="markdown"),
            Config.describe(output_format="json"),
            Config.describe(output_format="html"),
            Config.describe(output_format="dotenv"),
            Config.generate_env_example(),
        ):
            assert "extra_ignored_prefixes" not in output
            assert "APP_OTEL_" not in output

    def test_forbid_error_mentions_both_allowlists_without_values(self) -> None:
        config_cls = _prefix_exempt_config("forbid")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({"APP_PROT": "hunter2"})

        message = str(exc_info.value)
        assert "extra_ignored_vars or extra_ignored_prefixes" in message
        assert "hunter2" not in message

    def test_warn_message_mentions_both_allowlists_without_values(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        config_cls = _prefix_exempt_config("warn")

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config_cls.load_from_dict({"APP_PROT": "hunter2"})

        message = " ".join(record.getMessage() for record in caplog.records)
        assert "extra_ignored_vars or extra_ignored_prefixes" in message
        assert "hunter2" not in message


class TestIgnoredPrefixSpecificity:
    """Longest-Prefix-Wins precedence between an exemption and a declared section.

    An ignored prefix only exempts a candidate when it is at least as specific
    as the longest declared ``env_prefix`` that candidate matches. Ties exempt,
    longer entries exempt, and a shorter stem never hides a typo inside a
    more-specific declared section.
    """

    def test_broad_entry_does_not_shadow_a_more_specific_section(self) -> None:
        config_cls = _cloud_tree("forbid", frozenset({"CLOUD_"}))

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({"CLOUD_AI_ENDPOIT": "hunter2"})

        assert exc_info.value.env_var_name == "CLOUD_AI_ENDPOIT"
        assert exc_info.value.value is None
        assert "hunter2" not in str(exc_info.value)

    def test_broad_stem_without_the_separator_does_not_shadow_a_root_prefix(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"APP"})
            port: int = Field(default=1)

        with pytest.raises(UnknownFieldError) as exc_info:
            Config.load_from_dict({"APP_TYPO": "1"})

        assert exc_info.value.env_var_name == "APP_TYPO"

    def test_entry_matching_the_root_prefix_still_exempts_its_own_namespace(self) -> None:
        """A tie exempts, so the ignored section's unrelated keys stay quiet."""
        config_cls = _cloud_tree("forbid", frozenset({"CLOUD_"}))

        config = config_cls.load_from_dict({"CLOUD_LEGACY_FLAG": "on", "CLOUD_REGION": "us"})

        assert config.region == "us"

    def test_entry_matching_the_child_prefix_exempts_only_the_child(self) -> None:
        config_cls = _cloud_tree("forbid", frozenset({"CLOUD_AI_"}))

        config = config_cls.load_from_dict({"CLOUD_AI_LEGACY_ENDPOINT": "grpc://ai"})

        assert config.ai.endpoint == ""

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load_from_dict({"CLOUD_RUNTIME_FLAG": "on"})

        assert exc_info.value.env_var_name == "CLOUD_RUNTIME_FLAG"

    def test_three_level_tree_protects_the_deepest_section(self) -> None:
        class CloudAiLlm(DotEnvConfig):
            env_prefix = "CLOUD_AI_LLM_"
            model: str = Field(default="")

        class CloudAi(DotEnvConfig):
            env_prefix = "CLOUD_AI_"
            endpoint: str = Field(default="")
            llm: CloudAiLlm = Field(default_factory=CloudAiLlm)

        class Cloud(DotEnvConfig):
            env_prefix = "CLOUD_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"CLOUD_"})
            ai: CloudAi = Field(default_factory=CloudAi)

        config = Cloud.load_from_dict({"CLOUD_OWNER": "platform"})

        assert config.ai.llm.model == ""
        for candidate in ("CLOUD_AI_ENDPOIT", "CLOUD_AI_LLM_MDOEL"):
            with pytest.raises(UnknownFieldError) as exc_info:
                Cloud.load_from_dict({candidate: "1"})

            assert exc_info.value.env_var_name == candidate

    def test_exact_ignored_var_stays_unconditional_inside_a_specific_section(self) -> None:
        """Name exemptions do not compare lengths; a broad prefix never narrows them."""

        class CloudAi(DotEnvConfig):
            env_prefix = "CLOUD_AI_"
            endpoint: str = Field(default="")

        class Cloud(DotEnvConfig):
            env_prefix = "CLOUD_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"CLOUD_"})
            extra_ignored_vars = frozenset({"CLOUD_AI_LEGACY_ENDPOINT"})
            ai: CloudAi = Field(default_factory=CloudAi)

        config = Cloud.load_from_dict({"CLOUD_AI_LEGACY_ENDPOINT": "grpc://ai"})

        assert config.ai.endpoint == ""

    def test_warn_policy_applies_the_same_specificity(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        config_cls = _cloud_tree("warn", frozenset({"CLOUD_"}))

        with caplog.at_level("WARNING", logger="dotenvmodel"):
            config_cls.load_from_dict({"CLOUD_AI_ENDPOIT": "hunter2", "CLOUD_OTHER": "on"})

        message = " ".join(record.getMessage() for record in caplog.records)
        assert "CLOUD_AI_ENDPOIT" in message
        assert "CLOUD_OTHER" not in message
        assert "hunter2" not in message

    def test_environment_load_reports_a_more_specific_typo(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_cls = _cloud_tree("forbid", frozenset({"CLOUD_"}))

        monkeypatch.setenv("CLOUD_AI_ENDPOIT", "1")
        monkeypatch.setenv("CLOUD_OTHER", "2")
        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(read_dotfiles=False)

        assert exc_info.value.env_var_name == "CLOUD_AI_ENDPOIT"

    def test_dotfile_load_reports_a_more_specific_typo(self, tmp_path: Path) -> None:
        config_cls = _cloud_tree("forbid", frozenset({"CLOUD_"}))
        (tmp_path / ".env").write_text("CLOUD_AI_ENDPOIT=1\nCLOUD_OTHER=2\n")

        with pytest.raises(UnknownFieldError) as exc_info:
            config_cls.load(env_dir=tmp_path, read_environ=False)

        assert exc_info.value.env_var_name == "CLOUD_AI_ENDPOIT"

    def test_introspection_still_lists_every_declared_section(self) -> None:
        config_cls = _cloud_tree("forbid", frozenset({"CLOUD_"}))

        assert config_cls.env_prefixes() == frozenset({"CLOUD_", "CLOUD_AI_"})


class TestIgnoredPrefixesInheritance:
    def test_inherited_when_omitted(self) -> None:
        class Base(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"APP_OTEL_"})

        class Child(Base):
            port: int = Field(default=1)

        assert Child.load_from_dict({"APP_OTEL_TRACE": "on"}).port == 1

    def test_cleared_by_redeclaring_an_empty_frozenset(self) -> None:
        class Base(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"APP_OTEL_"})

        class Child(Base):
            extra_ignored_prefixes = frozenset()
            port: int = Field(default=1)

        with pytest.raises(UnknownFieldError) as exc_info:
            Child.load_from_dict({"APP_OTEL_TRACE": "on"})

        assert exc_info.value.env_var_name == "APP_OTEL_TRACE"

    def test_extended_by_union_with_the_base_prefixes(self) -> None:
        class Base(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"APP_OTEL_"})

        class Child(Base):
            extra_ignored_prefixes = Base.extra_ignored_prefixes | frozenset({"APP_FEATURE_"})
            port: int = Field(default=1)

        config = Child.load_from_dict({"APP_OTEL_TRACE": "on", "APP_FEATURE_FLAG": "on"})

        assert config.port == 1


class TestIgnoredPrefixesDeclaration:
    @pytest.mark.parametrize(
        "declared",
        [
            "APP_OTEL_",
            b"APP_OTEL_",
            bytearray(b"APP_OTEL_"),
            {"APP_OTEL_"},
            ["APP_OTEL_"],
            ("APP_OTEL_",),
            {"APP_OTEL_": True},
            None,
        ],
        ids=["str", "bytes", "bytearray", "set", "list", "tuple", "dict", "none"],
    )
    def test_non_frozenset_container_is_rejected_at_class_definition(
        self, declared: object
    ) -> None:
        """The default policy is ``"ignore"``, so validation is policy-independent."""
        with pytest.raises(TypeError, match="extra_ignored_prefixes"):
            # Deliberately invalid values: exercise the class-definition guard.
            class Config(DotEnvConfig):
                extra_ignored_prefixes = declared  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]

    def test_generator_is_rejected_at_class_definition(self) -> None:
        with pytest.raises(TypeError, match="extra_ignored_prefixes"):
            # Deliberately invalid value: exercises the class-definition guard.
            class Config(DotEnvConfig):
                extra_ignored_prefixes = (name for name in ["APP_OTEL_"])  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]

    def test_non_str_entry_is_rejected_at_class_definition(self) -> None:
        with pytest.raises(TypeError, match="entries must be str"):
            # Deliberately invalid value: exercises the class-definition guard.
            class Config(DotEnvConfig):
                extra_ignored_prefixes = frozenset({1})  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]

    @pytest.mark.parametrize(
        "entry",
        ["", "   ", "\t\n"],
        ids=["empty", "spaces", "tabs-newlines"],
    )
    def test_blank_entry_is_rejected_at_class_definition(self, entry: str) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            # Deliberately invalid value: exercises the class-definition guard.
            class Config(DotEnvConfig):
                extra_ignored_prefixes = frozenset({entry})

    def test_declaration_is_not_discovered_as_a_field(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_prefixes = frozenset({"APP_OTEL_"})
            port: int = Field(default=1)

        assert Config.load_from_dict({"APP_OTEL_TRACE": "on"}).port == 1
        assert "extra_ignored_prefixes" not in Config.get_fields()

    def test_invalid_value_from_a_plain_mixin_is_rejected(self) -> None:
        """A reused mixin must not bypass the prefix allowlist's declaration guard."""

        class InvalidIgnoredPrefixes:
            extra_ignored_prefixes = ("APP_OTEL_",)

        with pytest.raises(TypeError, match="extra_ignored_prefixes"):

            class Config(InvalidIgnoredPrefixes, DotEnvConfig):
                pass

    def test_base_default_is_empty(self) -> None:
        assert DotEnvConfig.extra_ignored_prefixes == frozenset()


class _AssembledAiSection(DotEnvConfig):
    """The most specific declared section in the assembled tree."""

    env_prefix = "CLOUD_AI_"
    endpoint: str = Field(default="")


class _AssembledCloudSection(DotEnvConfig):
    """A broad `CLOUD_` section with its own literal prefix exemption."""

    env_prefix = "CLOUD_"
    extra_ignored_prefixes: ClassVar[frozenset[str]] = frozenset({"CLOUD_"})
    region: str = Field(default="eu")
    ai: _AssembledAiSection = Field(default_factory=_AssembledAiSection)


class _AssembledConfig(DotEnvConfig):
    """A mixed empty-prefix root exercising every setting together."""

    env_prefix: ClassVar[str] = ""
    strip_strings: ClassVar[bool] = True
    extra_policy: ClassVar[Literal["ignore", "warn", "forbid"]] = "forbid"
    extra_policy_scope: ClassVar[Literal["all", "dotenv"]] = "dotenv"
    extra_ignored_prefixes: ClassVar[frozenset[str]] = frozenset({"CLOUD_AI_OTEL_"})

    debug: bool = Field(default=False)
    cloud: _AssembledCloudSection = Field(default_factory=_AssembledCloudSection)


class TestAssembledScopePolicyAndPrefixes:
    """Every setting works together through the real entry points."""

    def test_load_reads_every_section_with_ambient_keys_out_of_scope(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AMBIENT_ONLY", "1")
        # An ambient key inside the tree's prefixes is outside a dotenv-only scan.
        monkeypatch.setenv("CLOUD_AI_TYPO", "1")
        (tmp_path / ".env").write_text(
            "DEBUG=true\n"
            "CLOUD_REGION=  eu-west  \n"
            "CLOUD_AI_ENDPOINT=https://ai.internal\n"
            "CLOUD_OTHER=shared\n"
            "CLOUD_AI_OTEL_TRACE=1\n"
        )

        config = _AssembledConfig.load(env_dir=tmp_path)

        assert config.debug is True
        assert config.cloud.region == "eu-west"
        assert config.cloud.ai.endpoint == "https://ai.internal"
        assert config.field_sources["debug"] == "dotenv"
        assert config.cloud.field_sources["region"] == "dotenv"

    def test_broad_ignore_does_not_hide_a_more_specific_section(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("CLOUD_OTHER=shared\nCLOUD_AI_ENDPOIT=typo\n")

        with pytest.raises(UnknownFieldError) as exc_info:
            _AssembledConfig.load(env_dir=tmp_path)

        assert exc_info.value.env_var_name == "CLOUD_AI_ENDPOIT"

    def test_reload_rereads_the_dotfiles_without_scanning_ambient_keys(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dotenv_path = tmp_path / ".env"
        dotenv_path.write_text("CLOUD_REGION=eu\n")
        config = _AssembledConfig.load(env_dir=tmp_path)

        monkeypatch.setenv("AMBIENT_ONLY", "1")
        dotenv_path.write_text("CLOUD_REGION=us\nCLOUD_OTHER=shared\n")
        config.reload()

        assert config.cloud.region == "us"

    def test_cached_reuses_a_dotenv_scoped_load(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AMBIENT_ONLY", "1")
        (tmp_path / ".env").write_text("DEBUG=true\n")
        _AssembledConfig.reset_cached()

        try:
            config = _AssembledConfig.cached(env_dir=tmp_path)

            assert config.debug is True
            assert _AssembledConfig.cached() is config
        finally:
            _AssembledConfig.reset_cached()

    def test_dict_load_checks_the_callers_keys_with_the_same_prefix_rule(self) -> None:
        with pytest.raises(UnknownFieldError) as exc_info:
            _AssembledConfig.load_from_dict({"CLOUD_AI_ENDPOIT": "typo"})

        assert exc_info.value.env_var_name == "CLOUD_AI_ENDPOIT"

        loaded = _AssembledConfig.load_from_dict(
            {
                "DEBUG": "true",
                "CLOUD_AI_ENDPOINT": "https://ai.internal",
                "CLOUD_OTHER": "shared",
            }
        )
        assert loaded.debug is True
        assert loaded.cloud.ai.endpoint == "https://ai.internal"


class _ScanLoadDatabase(DotEnvConfig):
    """A nested section for the scan and load suggestion parity check."""

    env_prefix = "APP_DB_"
    host: str = Field(default="localhost")


class _ScanLoadConfig(DotEnvConfig):
    """A strict root whose typos both entry points report identically."""

    env_prefix = "APP_"
    extra_policy: ClassVar[Literal["ignore", "warn", "forbid"]] = "forbid"
    port: int = Field(default=8000)
    database: _ScanLoadDatabase = Field(default_factory=_ScanLoadDatabase)


class TestScannedAndLoadedSuggestionsAgree:
    """A scan and a load of the same schema suggest the same declared names."""

    def test_scan_and_load_report_the_same_declared_names(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        values = {"APP_PROT": "9000", "APP_DB_HOTS": "db", "APP_ZZZ": "1"}
        for name, value in values.items():
            monkeypatch.setenv(name, value)

        params = LoadParams(
            env="test",
            override=False,
            env_dir=tmp_path,
            read_dotfiles=False,
            read_environ=True,
            load_local=False,
        )
        report = inspect_env_vars([_ScanLoadConfig], params=params, environ=values)

        with pytest.raises(MultipleValidationErrors) as exc_info:
            _ScanLoadConfig.load(env_dir=tmp_path, read_dotfiles=False)
        loaded = {
            error.env_var_name: error.suggestions
            for error in exc_info.value.errors
            if isinstance(error, UnknownFieldError)
        }

        scanned = {unknown.name: unknown.suggestions for unknown in report.unknown}
        assert (
            scanned
            == loaded
            == {
                "APP_DB_HOTS": ("APP_DB_HOST",),
                "APP_PROT": ("APP_PORT",),
                "APP_ZZZ": (),
            }
        )
        assert report.sources["APP_PROT"] == ("environ",)
