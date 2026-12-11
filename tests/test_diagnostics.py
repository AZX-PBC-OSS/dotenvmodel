"""Tests for ``find_unknown_env_vars()``: multi-config namespace diagnostics.

An application that composes sibling config classes over shared ``.env`` files
or one process environment cannot run a single config's ``extra_policy`` in
isolation, so ``find_unknown_env_vars()`` scans the whole set at once. These
tests cover the observable contract of that scan: sibling and nested
recognition, allowlists, mixed prefixed/unprefixed scope, canonical source
attribution, deterministic typo suggestions, fail-fast validation before any
dotfile I/O, the per-root prefix-scope requirement for the unbounded ambient
environment, and values-free reporting.
"""

import logging
import os
from collections.abc import Sequence
from pathlib import Path

import pytest

from dotenvmodel import DotEnvConfig, Field, UnknownEnvVar, find_unknown_env_vars
from dotenvmodel.exceptions import UnknownFieldError
from dotenvmodel.fields import FieldInfo
from dotenvmodel.loading import DotenvLayer

# Every env-var prefix any test in this module scans through ``os.environ``.
# Add a prefix here when a test starts scanning it.
_SCANNED_PREFIXES = (
    "APP_",
    "WORKER_",
    "DB_",
)


@pytest.fixture(autouse=True)
def _isolate_scanned_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip ambient variables under every prefix this module scans.

    The ambient-environment tests read ``os.environ``, so an exported
    ``APP_PORT`` or ``DB_HOST`` from a developer shell would silently join the
    scan (and change its result). Each test sets exactly the keys it exercises;
    ``monkeypatch`` restores everything afterwards.
    """
    for name in list(os.environ):
        if name.startswith(_SCANNED_PREFIXES):
            monkeypatch.delenv(name)


class _DatabaseSection(DotEnvConfig):
    """A ``DB_``-prefixed child section used as a nested leaf source."""

    env_prefix = "DB_"
    host: str = Field(default="localhost")
    port: int = Field(default=5432)


class _AppConfig(DotEnvConfig):
    """Prefixed root with a plain field, an absolute alias, and a nested section."""

    env_prefix = "APP_"
    port: int = Field(default=8000)
    api_base_url: str = Field(default="", alias="API_BASE_URL")
    db: _DatabaseSection = Field(default_factory=_DatabaseSection)


class _WorkerConfig(DotEnvConfig):
    """An unrelated sibling config with its own prefix."""

    env_prefix = "WORKER_"
    queue: str = Field(default="default")


class _UnprefixedConfig(DotEnvConfig):
    """A config with no prefix at all, reading an unprefixed variable."""

    name: str = Field(default="app")


def _names(reports: Sequence[UnknownEnvVar]) -> list[str]:
    """Return just the reported variable names, for concise assertions."""
    return [report.name for report in reports]


def _scan_with_ignore_argument(name: str, value: object, tmp_path: Path) -> list[UnknownEnvVar]:
    """Scan with a deliberately ill-typed value for one ignore argument.

    The invalid-input matrix needs to pass values the signature forbids, so the
    two narrow suppressions live here once instead of in every test case.
    """
    if name == "extra_ignored_vars":
        return find_unknown_env_vars(
            [_AppConfig],
            env_dir=tmp_path / "missing",
            extra_ignored_vars=value,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        )
    return find_unknown_env_vars(
        [_AppConfig],
        env_dir=tmp_path / "missing",
        extra_ignored_prefixes=value,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    )


class TestPublicSurface:
    """The documented import paths and report shape."""

    def test_top_level_reexports_are_the_module_objects(self) -> None:
        from dotenvmodel import UnknownEnvVar as TopLevelReport
        from dotenvmodel import find_unknown_env_vars as top_level_scan
        from dotenvmodel.diagnostics import UnknownEnvVar as ModuleReport
        from dotenvmodel.diagnostics import find_unknown_env_vars as module_scan

        assert TopLevelReport is ModuleReport
        assert top_level_scan is module_scan

    def test_report_defaults_to_no_suggestions(self) -> None:
        report = UnknownEnvVar(name="APP_PROT", sources=("dotenv",))

        assert report.suggestions == ()
        assert report.name == "APP_PROT"
        assert report.sources == ("dotenv",)


class TestSiblingRecognition:
    """A variable any scanned config reads or exempts is not unknown."""

    def test_variables_read_by_any_sibling_are_recognised(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig, _WorkerConfig],
            environ={
                "APP_PORT": "9000",
                "API_BASE_URL": "https://example.com",
                "DB_HOST": "db.internal",
                "DB_PORT": "5433",
                "WORKER_QUEUE": "jobs",
            },
            read_dotfiles=False,
        )

        assert reports == []

    def test_unknown_variable_is_reported_by_name(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig, _WorkerConfig],
            environ={"APP_PORT": "9000", "APP_PROT": "9090"},
            read_dotfiles=False,
        )

        assert _names(reports) == ["APP_PROT"]

    def test_unknowns_in_sibling_and_nested_prefixes_are_reported(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig, _WorkerConfig],
            environ={"APP_PROT": "1", "DB_PROT": "1", "WORKER_QUEU": "jobs"},
            read_dotfiles=False,
        )

        assert _names(reports) == ["APP_PROT", "DB_PROT", "WORKER_QUEU"]

    def test_absolute_alias_is_recognised_without_the_prefix(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig], environ={"API_BASE_URL": "https://example.com"}, read_dotfiles=False
        )

        assert reports == []

    def test_nested_section_variables_are_recognised(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig], environ={"DB_HOST": "db.internal", "DB_PORT": "5433"}, read_dotfiles=False
        )

        assert reports == []

    def test_root_selector_variable_is_recognised(self) -> None:
        class EnvSelected(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            port: int = Field(default=8000)

        reports = find_unknown_env_vars(
            [EnvSelected], environ={"APP_ENVIRONMENT": "prod", "APP_PORT": "1"}, read_dotfiles=False
        )

        assert reports == []

    def test_class_allowlists_are_recognised(self) -> None:
        class WithAllowlists(DotEnvConfig):
            env_prefix = "APP_"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
            extra_ignored_prefixes = frozenset({"APP_OTEL_"})
            port: int = Field(default=8000)

        reports = find_unknown_env_vars(
            [WithAllowlists],
            environ={"APP_LEGACY_FLAG": "on", "APP_OTEL_TRACE": "1"},
            read_dotfiles=False,
        )

        assert reports == []

    def test_caller_allowlists_extend_the_scanned_trees(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig],
            environ={"APP_LEGACY_FLAG": "on", "APP_OTEL_TRACE": "1"},
            read_dotfiles=False,
            extra_ignored_vars=["APP_LEGACY_FLAG"],
            extra_ignored_prefixes=["APP_OTEL_"],
        )

        assert reports == []

    def test_caller_prefix_allowlist_matches_literally(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig],
            environ={"APP_OTELITY": "1"},
            read_dotfiles=False,
            extra_ignored_prefixes=["APP_OTEL_"],
        )

        assert _names(reports) == ["APP_OTELITY"]

    def test_keys_outside_the_tree_prefixes_are_not_reported(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig], environ={"SVC_TYPO": "1"}, read_dotfiles=False
        )

        assert reports == []

    def test_mixed_prefixed_and_unprefixed_roots_keep_unprefixed_keys_in_scope(self) -> None:
        """An unprefixed sibling must not have its unknown keys hidden by a prefixed one."""
        reports = find_unknown_env_vars(
            [_AppConfig, _UnprefixedConfig],
            environ={
                "APP_PORT": "9000",
                "APP_PROT": "9090",
                "NAME": "app",
                "OTHER_KEY": "x",
            },
            read_dotfiles=False,
        )

        assert _names(reports) == ["APP_PROT", "OTHER_KEY"]

    def test_optional_nested_section_is_a_scalar_leaf_like_extra_policy(self) -> None:
        class OptionalHolder(DotEnvConfig):
            section: _DatabaseSection | None = Field(default=None)

        reports = find_unknown_env_vars(
            [OptionalHolder], environ={"DB_HOST": "db.internal"}, read_dotfiles=False
        )

        assert _names(reports) == ["DB_HOST"]

    def test_duplicate_configs_do_not_change_the_report(self) -> None:
        single = find_unknown_env_vars([_AppConfig], environ={"APP_PROT": "1"}, read_dotfiles=False)
        duplicated = find_unknown_env_vars(
            [_AppConfig, _AppConfig], environ={"APP_PROT": "1"}, read_dotfiles=False
        )

        assert duplicated == single


class TestSourceAttribution:
    """Each report names the source(s) the key was actually found in."""

    def test_dotfile_only_report_is_attributed_to_dotenv(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("APP_PROT=9090\n")

        reports = find_unknown_env_vars([_AppConfig], env_dir=tmp_path, read_environ=False)

        assert [(report.name, report.sources) for report in reports] == [("APP_PROT", ("dotenv",))]

    def test_environment_only_report_is_attributed_to_environ(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig], environ={"APP_PROT": "9090"}, read_dotfiles=False
        )

        assert [(report.name, report.sources) for report in reports] == [("APP_PROT", ("environ",))]

    def test_key_in_both_sources_lists_both_in_canonical_order(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("APP_SHARED=1\n")

        reports = find_unknown_env_vars([_AppConfig], env_dir=tmp_path, environ={"APP_SHARED": "2"})

        assert [(report.name, report.sources) for report in reports] == [
            ("APP_SHARED", ("dotenv", "environ"))
        ]

    def test_report_is_sorted_by_name(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig],
            environ={"APP_ZULU": "1", "APP_ALPHA": "2", "APP_MIKE": "3"},
            read_dotfiles=False,
        )

        assert _names(reports) == ["APP_ALPHA", "APP_MIKE", "APP_ZULU"]

    @pytest.mark.parametrize("override", [True, False], ids=["dotfiles-win", "environment-wins"])
    def test_override_does_not_hide_a_layer(self, override: bool, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("APP_PROT=1\n")

        reports = find_unknown_env_vars(
            [_AppConfig],
            env_dir=tmp_path,
            environ={"APP_PROT": "2"},
            override=override,
        )

        assert [(report.name, report.sources) for report in reports] == [
            ("APP_PROT", ("dotenv", "environ"))
        ]

    def test_explicit_layer_beats_a_dotfile_reading_env_var(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "false")
        layer = DotenvLayer(values={"APP_PROT": "1"}, base_dir=tmp_path, files=())

        reports = find_unknown_env_vars(
            [_AppConfig],
            dotenv_layer=layer,
            env_dir=tmp_path / "missing-directory",
            read_environ=False,
        )

        assert [(report.name, report.sources) for report in reports] == [("APP_PROT", ("dotenv",))]

    def test_explicit_mapping_beats_a_read_environ_env_var(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DOTENV_READ_ENVIRON", "false")

        reports = find_unknown_env_vars(
            [_AppConfig], environ={"APP_PROT": "1"}, read_dotfiles=False
        )

        assert [(report.name, report.sources) for report in reports] == [("APP_PROT", ("environ",))]


class TestSuggestions:
    """Typo suggestions are deterministic, bounded, and drawn from declared names."""

    def test_near_miss_suggests_the_declared_name(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig], environ={"APP_PROT": "9090"}, read_dotfiles=False
        )

        assert reports[0].suggestions[0] == "APP_PORT"

    def test_suggestions_are_bounded_and_ordered(self) -> None:
        class PoolConfig(DotEnvConfig):
            env_prefix = "APP_"
            pool_size: int = Field(default=1)
            pool_max: int = Field(default=1)
            pool_min: int = Field(default=1)
            pool_limit: int = Field(default=1)

        reports = find_unknown_env_vars(
            [PoolConfig], environ={"APP_POOL": "1"}, read_dotfiles=False
        )

        assert reports[0].suggestions == ("APP_POOL_MIN", "APP_POOL_MAX", "APP_POOL_SIZE")

    def test_suggestions_use_the_documented_similarity_cutoff(self) -> None:
        # APP_ has 2/3 similarity to APP_PORT: accepted at 0.6, rejected at 0.7.
        reports = find_unknown_env_vars([_AppConfig], environ={"APP_": "1"}, read_dotfiles=False)

        assert reports[0].suggestions == ("APP_PORT",)

    def test_distant_name_gets_no_suggestion(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig], environ={"APP_ZZZZZZZZZZ": "1"}, read_dotfiles=False
        )

        assert reports[0].suggestions == ()

    def test_suggestions_are_deterministic(self) -> None:
        first = find_unknown_env_vars([_AppConfig], environ={"APP_TPORT": "1"}, read_dotfiles=False)
        second = find_unknown_env_vars(
            [_AppConfig], environ={"APP_TPORT": "1"}, read_dotfiles=False
        )

        assert first == second

    def test_ignored_names_and_prefixes_are_never_suggested(self) -> None:
        class WithIgnored(DotEnvConfig):
            env_prefix = "APP_"
            extra_ignored_vars = frozenset({"APP_PROD"})
            extra_ignored_prefixes = frozenset({"APP_PR0_"})
            port: int = Field(default=8000)

        reports = find_unknown_env_vars(
            [WithIgnored],
            environ={"APP_PROT": "1"},
            read_dotfiles=False,
            extra_ignored_vars=["APP_PROF"],
            extra_ignored_prefixes=["APP_PR1_"],
        )

        assert reports[0].suggestions == ("APP_PORT",)

    def test_suggestions_include_the_root_selector(self) -> None:
        class EnvSelected(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            port: int = Field(default=8000)

        reports = find_unknown_env_vars(
            [EnvSelected], environ={"APP_ENVIRONMNT": "prod"}, read_dotfiles=False
        )

        assert reports[0].suggestions[0] == "APP_ENVIRONMENT"

    def test_suggestions_are_skipped_when_disabled(self) -> None:
        enabled = find_unknown_env_vars(
            [_AppConfig], environ={"APP_PROT": "1"}, read_dotfiles=False
        )
        disabled = find_unknown_env_vars(
            [_AppConfig],
            environ={"APP_PROT": "1"},
            read_dotfiles=False,
            include_suggestions=False,
        )

        assert _names(disabled) == _names(enabled) == ["APP_PROT"]
        assert disabled[0].suggestions == ()
        assert enabled[0].suggestions != ()


class TestInputValidation:
    """Invalid arguments fail fast with the documented type, before any I/O.

    Every case points ``env_dir`` at a directory that does not exist: a scan
    that read dotfiles first would raise ``FileNotFoundError`` instead.
    """

    @pytest.mark.parametrize("value", [1, 0, "true", None], ids=["int", "zero", "string", "none"])
    def test_include_suggestions_must_be_a_bool(self, value: object, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="include_suggestions"):
            # Deliberately invalid: exercises the runtime guard.
            find_unknown_env_vars(
                [_AppConfig],
                env_dir=tmp_path / "missing",
                include_suggestions=value,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    @pytest.mark.parametrize("name", ["extra_ignored_vars", "extra_ignored_prefixes"])
    @pytest.mark.parametrize(
        "value", ["APP_X", b"APP_X", bytearray(b"APP_X")], ids=["str", "bytes", "bytearray"]
    )
    def test_bare_string_ignore_iterable_is_rejected(
        self, name: str, value: object, tmp_path: Path
    ) -> None:
        with pytest.raises(TypeError, match=f"{name}.*single"):
            _scan_with_ignore_argument(name, value, tmp_path)

    @pytest.mark.parametrize("name", ["extra_ignored_vars", "extra_ignored_prefixes"])
    def test_non_iterable_ignore_value_is_rejected(self, name: str, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match=f"{name} must be an iterable"):
            _scan_with_ignore_argument(name, 5, tmp_path)

    @pytest.mark.parametrize("name", ["extra_ignored_vars", "extra_ignored_prefixes"])
    def test_non_string_ignore_entry_is_rejected(self, name: str, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match=f"{name} entries must be str"):
            _scan_with_ignore_argument(name, ["APP_X", 5], tmp_path)

    @pytest.mark.parametrize("name", ["extra_ignored_vars", "extra_ignored_prefixes"])
    @pytest.mark.parametrize("entry", ["", "   "], ids=["empty", "whitespace"])
    def test_blank_ignore_entry_is_rejected(self, name: str, entry: str, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=f"{name} entries must be non-empty"):
            _scan_with_ignore_argument(name, [entry], tmp_path)

    def test_non_mapping_environ_is_rejected_without_echoing_values(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="environ must be a Mapping") as exc_info:
            # Deliberately invalid: exercises the runtime guard.
            find_unknown_env_vars(
                [_AppConfig],
                env_dir=tmp_path / "missing",
                environ=["hunter2"],  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

        assert "hunter2" not in str(exc_info.value)

    @pytest.mark.parametrize("key", [b"APP_PORT", 1], ids=["bytes", "int"])
    def test_non_string_environ_key_is_rejected(self, key: object, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="environ keys must be str"):
            # Deliberately a non-str key (os.environb is the realistic case).
            find_unknown_env_vars(
                [_AppConfig],
                env_dir=tmp_path / "missing",
                environ={key: "1"},  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    def test_non_layer_dotenv_layer_is_rejected_without_echoing_values(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(TypeError, match="dotenv_layer must be a DotenvLayer") as exc_info:
            # Deliberately invalid: exercises the runtime guard.
            find_unknown_env_vars(
                [_AppConfig],
                env_dir=tmp_path / "missing",
                dotenv_layer={"APP_SECRET": "hunter2"},  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

        assert "hunter2" not in str(exc_info.value)

    def test_read_dotfiles_false_with_a_layer_is_rejected(self, tmp_path: Path) -> None:
        layer = DotenvLayer(values={"APP_PROT": "1"}, base_dir=tmp_path, files=())

        with pytest.raises(ValueError, match="read_dotfiles=False contradicts dotenv_layer"):
            find_unknown_env_vars(
                [_AppConfig],
                env_dir=tmp_path / "missing",
                read_dotfiles=False,
                dotenv_layer=layer,
            )

    def test_read_environ_false_with_a_mapping_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="read_environ=False contradicts environ"):
            find_unknown_env_vars(
                [_AppConfig],
                env_dir=tmp_path / "missing",
                read_environ=False,
                environ={"APP_PROT": "1"},
            )

    def test_bare_class_is_rejected_as_configs(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="configs must be an iterable"):
            # Deliberately a bare class rather than an iterable of classes.
            find_unknown_env_vars(_AppConfig, env_dir=tmp_path / "missing")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    def test_base_class_entry_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="not DotEnvConfig itself"):
            find_unknown_env_vars([DotEnvConfig], env_dir=tmp_path / "missing")

    @pytest.mark.parametrize("entry", [object, object()], ids=["class", "instance"])
    def test_non_config_entry_is_rejected(self, entry: object, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="configs entries must be DotEnvConfig subclasses"):
            # Deliberately a non-config entry: exercises the runtime guard.
            find_unknown_env_vars([entry], env_dir=tmp_path / "missing")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    def test_empty_configs_returns_no_reports_without_reading(self, tmp_path: Path) -> None:
        reports = find_unknown_env_vars([], env_dir=tmp_path / "missing")

        assert reports == []

    def test_cyclic_config_is_rejected_before_io(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A class-level cycle cannot be written declaratively, so the cyclic
        # schema is injected (auto-reverting) to prove the walk fails loudly
        # before any dotfile is read rather than recursing.
        class NodeA(DotEnvConfig):
            pass

        class NodeB(DotEnvConfig):
            pass

        monkeypatch.setattr(NodeA, "_fields", {"child": (NodeB, FieldInfo())})
        monkeypatch.setattr(NodeB, "_fields", {"parent": (NodeA, FieldInfo())})

        with pytest.raises(ValueError, match="cyclic nested configuration"):
            find_unknown_env_vars([NodeA], env_dir=tmp_path / "missing")

    def test_conflicting_selectors_need_an_explicit_env(self, tmp_path: Path) -> None:
        class First(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            port: int = Field(default=8000)

        class Second(DotEnvConfig):
            env_prefix = "WORKER_"
            env_selector_var = "WORKER_ENVIRONMENT"
            queue: str = Field(default="jobs")

        with pytest.raises(ValueError, match="conflicting env_selector_var") as exc_info:
            find_unknown_env_vars([First, Second], env_dir=tmp_path / "missing")

        assert "env=" in str(exc_info.value)

    def test_explicit_env_settles_a_selector_conflict(self, tmp_path: Path) -> None:
        class First(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            port: int = Field(default=8000)

        class Second(DotEnvConfig):
            env_prefix = "WORKER_"
            env_selector_var = "WORKER_ENVIRONMENT"
            queue: str = Field(default="jobs")

        (tmp_path / ".env.prod").write_text("APP_PROT=1\n")

        reports = find_unknown_env_vars(
            [First, Second], env="prod", env_dir=tmp_path, read_environ=False
        )

        assert _names(reports) == ["APP_PROT"]

    def test_agreed_selectors_choose_the_cascade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class First(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            port: int = Field(default=8000)

        class Second(DotEnvConfig):
            env_prefix = "WORKER_"
            env_selector_var = "APP_ENVIRONMENT"
            queue: str = Field(default="jobs")

        (tmp_path / ".env.prod").write_text("APP_PROT=1\n")
        (tmp_path / ".env.dev").write_text("APP_DEV_ONLY=1\n")
        monkeypatch.setenv("APP_ENVIRONMENT", "prod")

        reports = find_unknown_env_vars([First, Second], env_dir=tmp_path)

        assert _names(reports) == ["APP_PROT"]


class TestScopeGuards:
    """The unbounded process environment needs a prefix scope, per root."""

    def test_scoped_root_scans_the_ambient_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("APP_PROT", "9090")

        reports = find_unknown_env_vars([_AppConfig], read_dotfiles=False)

        assert [(report.name, report.sources) for report in reports] == [("APP_PROT", ("environ",))]

    def test_unscoped_root_is_rejected_before_dotfile_io(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="has no env_prefix") as exc_info:
            find_unknown_env_vars([_UnprefixedConfig], env_dir=tmp_path / "missing")

        assert "_UnprefixedConfig" in str(exc_info.value)

    def test_every_root_is_validated_independently(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("APP_PROT", "9090")

        with pytest.raises(ValueError, match="_UnprefixedConfig") as exc_info:
            find_unknown_env_vars([_AppConfig, _UnprefixedConfig], env_dir=tmp_path / "missing")

        assert "APP_PROT" not in str(exc_info.value)

    def test_caller_bounded_mapping_needs_no_scope(self) -> None:
        reports = find_unknown_env_vars(
            [_UnprefixedConfig],
            environ={"NAME": "app", "TYPO": "1"},
            read_dotfiles=False,
        )

        assert _names(reports) == ["TYPO"]

    def test_dotfile_only_scan_of_an_unprefixed_root_is_allowed(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("NAME=app\nTYPO=1\n")

        reports = find_unknown_env_vars([_UnprefixedConfig], env_dir=tmp_path, read_environ=False)

        assert _names(reports) == ["TYPO"]

    def test_empty_prefix_container_borrows_its_sections_scope(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Container(DotEnvConfig):
            env_prefix = ""
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        monkeypatch.setenv("DB_PROT", "1")

        reports = find_unknown_env_vars([Container], read_dotfiles=False)

        assert _names(reports) == ["DB_PROT"]

    def test_unprefixed_leaf_under_a_container_is_rejected(self, tmp_path: Path) -> None:
        class Container(DotEnvConfig):
            env_prefix = ""
            host: str = Field(default="localhost")
            db: _DatabaseSection = Field(default_factory=_DatabaseSection)

        with pytest.raises(ValueError, match="would read unprefixed") as exc_info:
            find_unknown_env_vars([Container], env_dir=tmp_path / "missing")

        assert "host" in str(exc_info.value)


class TestDotfileScanning:
    """The cascade is read with the same knobs ``load()`` honours."""

    def test_invalid_env_is_rejected_before_dotfile_io(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="Invalid environment name"):
            find_unknown_env_vars([_AppConfig], env="../prod", env_dir=tmp_path / "missing")

    def test_missing_env_dir_raises_when_dotfiles_are_read(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            find_unknown_env_vars([_AppConfig], env_dir=tmp_path / "missing")

    def test_read_dotfiles_false_never_touches_the_directory(self, tmp_path: Path) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig],
            environ={"APP_PROT": "1"},
            env_dir=tmp_path / "missing",
            read_dotfiles=False,
        )

        assert _names(reports) == ["APP_PROT"]

    def test_load_local_controls_the_local_files(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("APP_BASE=1\n")
        (tmp_path / ".env.local").write_text("APP_LOCAL_ONLY=1\n")

        with_local = find_unknown_env_vars([_AppConfig], env_dir=tmp_path, read_environ=False)
        without_local = find_unknown_env_vars(
            [_AppConfig], env_dir=tmp_path, read_environ=False, load_local=False
        )

        assert _names(with_local) == ["APP_BASE", "APP_LOCAL_ONLY"]
        assert _names(without_local) == ["APP_BASE"]

    def test_env_selects_the_cascade_file(self, tmp_path: Path) -> None:
        (tmp_path / ".env.dev").write_text("APP_DEV_ONLY=1\n")
        (tmp_path / ".env.prod").write_text("APP_PROD_ONLY=1\n")

        production = find_unknown_env_vars(
            [_AppConfig], env="prod", env_dir=tmp_path, read_environ=False
        )

        assert _names(production) == ["APP_PROD_ONLY"]

    def test_surrogateescape_names_survive_verbatim(self, monkeypatch: pytest.MonkeyPatch) -> None:
        name = b"APP_BAD\xffNAME".decode("utf-8", "surrogateescape")
        monkeypatch.setenv(name, "1")

        reports = find_unknown_env_vars([_AppConfig], read_dotfiles=False)

        assert _names(reports) == [name]
        assert "\\udcff" in repr(reports[0].name)


class TestValuesFreeReporting:
    """A value in a scanned source never reaches the report."""

    def test_dotfile_reference_never_surfaces_the_referenced_secret(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SESSION_SECRET", "hunter2")
        (tmp_path / ".env").write_text("APP_TOKEN=${SESSION_SECRET}\nAPP_LEGACY=1\n")

        reports = find_unknown_env_vars([_AppConfig], env_dir=tmp_path)

        assert _names(reports) == ["APP_LEGACY", "APP_TOKEN"]
        assert "hunter2" not in repr(reports)
        for report in reports:
            assert "hunter2" not in report.name
            assert all("hunter2" not in suggestion for suggestion in report.suggestions)

    def test_environment_values_never_reach_the_report(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig], environ={"APP_SECRET_LEFTOVER": "hunter2"}, read_dotfiles=False
        )

        assert _names(reports) == ["APP_SECRET_LEFTOVER"]
        assert "hunter2" not in repr(reports)

    def test_scanned_values_never_reach_logs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv("APP_SECRET_LEFTOVER", "environment-hunter2")
        (tmp_path / ".env").write_text(
            "APP_FILE_SECRET=first-hunter2\nAPP_FILE_SECRET=second-hunter2\n"
        )

        with caplog.at_level(logging.DEBUG, logger="dotenvmodel"):
            reports = find_unknown_env_vars([_AppConfig], env_dir=tmp_path)

        assert _names(reports) == ["APP_FILE_SECRET", "APP_SECRET_LEFTOVER"]
        assert "hunter2" not in caplog.text


class TestParityWithExtraPolicy:
    """The scan and a strict ``extra_policy`` load classify keys identically."""

    def test_scan_reports_exactly_what_a_strict_load_rejects(self, tmp_path: Path) -> None:
        class StrictConfig(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
            extra_ignored_prefixes = frozenset({"APP_OTEL_"})
            port: int = Field(default=8000)

        (tmp_path / ".env").write_text(
            "APP_PORT=9000\nAPP_LEGACY_FLAG=on\nAPP_OTEL_TRACE=1\nAPP_PROT=9090\n"
        )

        scan = find_unknown_env_vars([StrictConfig], env_dir=tmp_path, read_environ=False)
        with pytest.raises(UnknownFieldError) as exc_info:
            StrictConfig.load(env_dir=tmp_path, read_environ=False)

        assert _names(scan) == [exc_info.value.env_var_name] == ["APP_PROT"]
