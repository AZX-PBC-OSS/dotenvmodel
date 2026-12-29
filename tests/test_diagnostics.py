"""Tests for ``find_unknown_env_vars()``: multi-config namespace diagnostics.

An application that composes sibling config classes over shared ``.env`` files
or one process environment cannot run a single config's ``extra_policy`` in
isolation, so ``find_unknown_env_vars()`` scans the whole set at once. These
tests cover the observable contract of that scan: sibling and nested
recognition, allowlists, mixed prefixed/unprefixed scope, canonical source
attribution, deterministic typo suggestions, fail-fast validation before any
dotfile I/O, the per-root prefix-scope requirement for the unbounded ambient
environment, and values-free reporting.

The module also owns the assembled cross-slice journey
(``TestAssembledMultiConfigJourney``): every introspection, secret-extraction,
and diagnostics surface running together over real files and the real
environment, proving the surfaces agree and stay secret-safe.
"""

import dataclasses
import logging
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import pytest

import dotenvmodel.diagnostics as diagnostics_mod
from dotenvmodel import (
    DotEnvConfig,
    EnvScanReport,
    Field,
    FieldSpec,
    HttpUrl,
    LoadParams,
    MultipleValidationErrors,
    PostgresDsn,
    SecretStr,
    UnknownEnvVar,
    find_unknown_env_vars,
    inspect_env_vars,
    resolve_load_params,
)
from dotenvmodel.diagnostics import EnvVarSource
from dotenvmodel.exceptions import UnknownFieldError
from dotenvmodel.loading import DotenvLayer
from tests.conftest import assert_secret_absent_from_chain, simulate_windows_environ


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


class _MixedCasePrefixConfig(DotEnvConfig):
    """A tree whose declared spelling is mixed case, as Windows reads it."""

    env_prefix = "App_"
    host: str = Field(default="localhost")


class _UnprefixedConfig(DotEnvConfig):
    """A config with no prefix at all, reading an unprefixed variable."""

    name: str = Field(default="app")


class _CloudAiConfig(DotEnvConfig):
    """The more-specific ``CLOUD_AI_`` section of ``_CloudConfig``."""

    env_prefix = "CLOUD_AI_"
    endpoint: str = Field(default="")


class _CloudConfig(DotEnvConfig):
    """A ``CLOUD_`` root exempting its whole namespace, with a nested AI section."""

    env_prefix = "CLOUD_"
    extra_ignored_prefixes = frozenset({"CLOUD_"})
    region: str = Field(default="eu")
    ai: _CloudAiConfig = Field(default_factory=_CloudAiConfig)


class _TaskQueueConfig(DotEnvConfig):
    """A ``TASKQ_`` tree whose shared stem must not inflate typo similarity."""

    env_prefix = "TASKQ_"
    log_level: str = Field(default="info")
    worker_count: int = Field(default=4)


class _IgnoredSuggestionConfig(DotEnvConfig):
    """A tree that exact-ignores a name no field reads."""

    env_prefix = "APP_"
    extra_ignored_vars = frozenset({"APP_PROD"})
    port: int = Field(default=8000)


class _OtlpSection(DotEnvConfig):
    """The longer-prefixed ``APP_TELEMETRY_`` section of its root."""

    env_prefix = "APP_TELEMETRY_"
    otlp_url: str = Field(default="")


class _TelemetryRootConfig(DotEnvConfig):
    """An ``APP_`` root mixing a bare field with a longer nested prefix."""

    env_prefix = "APP_"
    port: int = Field(default=8000)
    telemetry: _OtlpSection = Field(default_factory=_OtlpSection)


class _NamedServiceConfig(DotEnvConfig):
    """A ``MY_SERVICE_`` tree for an unscoped prefix-typo suggestion."""

    env_prefix = "MY_SERVICE_"
    port: int = Field(default=8000)


class _CasefoldPrefixConfig(DotEnvConfig):
    """A prefix whose casefold spelling is longer than its literal spelling."""

    env_prefix = "STRAßE_"
    port: int = Field(default=8000)


# PEP 695 aliases keep these cross-references lazy, so the cycle is declared
# the way a user would declare it.
type _CyclicChild = _CyclicSection | None
type _CyclicParent = _CyclicConfigRoot | None


class _CyclicConfigRoot(DotEnvConfig):
    """Root of a schema whose section points back at it."""

    env_prefix = "CYCLIC_"
    child: _CyclicChild = Field(default=None)


class _CyclicSection(DotEnvConfig):
    """Section closing the cycle by pointing back at the root."""

    env_prefix = "CYCLIC_SECTION_"
    parent: _CyclicParent = Field(default=None)


def _names(reports: Sequence[UnknownEnvVar]) -> list[str]:
    """Return just the reported variable names, for concise assertions."""
    return [report.name for report in reports]


def _load_params(
    env_dir: Path,
    *,
    env: str = "dev",
    read_dotfiles: bool = True,
    read_environ: bool = False,
    load_local: bool = False,
) -> LoadParams:
    """Build a fully resolved record rooted at *env_dir*, hermetic by default.

    The defaults read one dotfile cascade in the dev environment and ignore the
    process environment, so a scan taking this record touches no ambient knob.
    """
    return LoadParams(
        env=env,
        override=False,
        env_dir=env_dir,
        read_dotfiles=read_dotfiles,
        read_environ=read_environ,
        load_local=load_local,
    )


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

    def test_scan_report_and_inspector_are_reexported_from_both_paths(self) -> None:
        import dotenvmodel
        from dotenvmodel import EnvScanReport as TopLevelReport
        from dotenvmodel import inspect_env_vars as top_level_inspect
        from dotenvmodel.diagnostics import EnvScanReport as ModuleReport
        from dotenvmodel.diagnostics import inspect_env_vars as module_inspect

        assert TopLevelReport is ModuleReport
        assert top_level_inspect is module_inspect
        assert {"EnvScanReport", "inspect_env_vars"} <= set(dotenvmodel.__all__)

    def test_scan_report_is_frozen_slotted_and_keyword_only(self) -> None:
        report = EnvScanReport(recognized=("APP_PORT",))

        with pytest.raises(AttributeError):
            setattr(report, "recognized", ())  # noqa: B010  # Runtime immutability check.
        assert not hasattr(report, "__dict__")
        with pytest.raises(TypeError):
            EnvScanReport(("APP_PORT",))  # type: ignore[misc]  # ty: ignore[too-many-positional-arguments]


class TestScanReport:
    """``inspect_env_vars()`` reports the full names-only disposition split."""

    def test_report_partitions_recognized_ignored_and_unknown_names(self) -> None:
        class WithIgnores(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
            extra_ignored_prefixes = frozenset({"APP_OTEL_"})
            port: int = Field(default=8000)
            api_base_url: str = Field(default="", alias="API_BASE_URL")

        report = inspect_env_vars(
            [WithIgnores],
            environ={
                "APP_ENVIRONMENT": "prod",
                "APP_PORT": "8000",
                "API_BASE_URL": "https://example.com",
                "APP_LEGACY_FLAG": "1",
                "APP_OTEL_TRACE": "1",
                "APP_PROT": "9090",
                "OTHER_NAMESPACE": "1",
            },
            read_dotfiles=False,
        )

        assert isinstance(report, EnvScanReport)
        # The root selector, the prefixed field, and the unprefixed absolute
        # alias are recognized; an out-of-scope key never reaches the report.
        assert report.recognized == ("API_BASE_URL", "APP_ENVIRONMENT", "APP_PORT")
        assert report.ignored == ("APP_LEGACY_FLAG", "APP_OTEL_TRACE")
        assert [unknown.name for unknown in report.unknown] == ["APP_PROT"]
        assert report.unknown[0].suggestions == ("APP_PORT",)

        bucket_names = (
            set(report.recognized),
            set(report.ignored),
            {unknown.name for unknown in report.unknown},
        )
        assert len(set().union(*bucket_names)) == sum(len(bucket) for bucket in bucket_names)

    def test_find_unknown_env_vars_is_the_unknown_projection(self) -> None:
        environ = {"APP_PORT": "8000", "APP_PROT": "9090", "WORKER_TYPO": "1"}

        report = inspect_env_vars([_AppConfig, _WorkerConfig], environ=environ, read_dotfiles=False)
        unknowns = find_unknown_env_vars(
            [_AppConfig, _WorkerConfig], environ=environ, read_dotfiles=False
        )

        assert unknowns == list(report.unknown)
        assert [unknown.name for unknown in unknowns] == ["APP_PROT", "WORKER_TYPO"]

    def test_duplicate_candidates_across_sources_are_reported_once(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
            port: int = Field(default=1)

        entries = {"APP_PORT": "8000", "APP_LEGACY_FLAG": "1", "APP_TYPO": "1"}
        report = inspect_env_vars(
            [Config],
            dotenv_layer=DotenvLayer(values=entries, base_dir=tmp_path, files=()),
            environ=entries,
        )

        assert report.recognized == ("APP_PORT",)
        assert report.ignored == ("APP_LEGACY_FLAG",)
        assert [(u.name, u.sources) for u in report.unknown] == [
            ("APP_TYPO", ("dotenv", "environ"))
        ]

    def test_candidate_outside_every_owned_prefix_is_omitted(self) -> None:
        """A key in another namespace is omitted rather than classified."""
        report = inspect_env_vars(
            [_AppConfig],
            environ={"UNRELATED": "1", "APP_TYPO": "1"},
            read_dotfiles=False,
        )

        assert report.recognized == ()
        assert report.ignored == ()
        assert [unknown.name for unknown in report.unknown] == ["APP_TYPO"]

    def test_unscoped_tree_classifies_every_candidate(self) -> None:
        report = inspect_env_vars(
            [_UnprefixedConfig],
            environ={"NAME": "app", "DEBG": "1"},
            read_dotfiles=False,
        )

        assert report.recognized == ("NAME",)
        assert report.ignored == ()
        assert [unknown.name for unknown in report.unknown] == ["DEBG"]

    def test_exact_recognition_wins_over_class_and_caller_exemptions(self) -> None:
        """A declared variable also allowlisted by name or prefix stays recognized."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_ignored_vars = frozenset({"APP_PORT"})
            extra_ignored_prefixes = frozenset({"APP_"})
            port: int = Field(default=1)
            host: str = Field(default="localhost")

        report = inspect_env_vars(
            [Config],
            environ={"APP_PORT": "8000", "APP_HOST": "localhost", "APP_EXTRA": "1"},
            read_dotfiles=False,
            extra_ignored_vars=("APP_PORT", "APP_HOST"),
            extra_ignored_prefixes=("APP_",),
        )

        assert report.recognized == ("APP_HOST", "APP_PORT")
        assert report.ignored == ("APP_EXTRA",)
        assert report.unknown == ()

    def test_exemptions_stay_literal_and_case_sensitive(self) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
            port: int = Field(default=1)

        report = inspect_env_vars(
            [Config],
            environ={"APP_LEGACY_FLAG": "1", "APP_legacy_flag": "1"},
            read_dotfiles=False,
        )

        assert report.recognized == ()
        assert report.ignored == ("APP_LEGACY_FLAG",)
        assert [unknown.name for unknown in report.unknown] == ["APP_legacy_flag"]

    def test_prefix_exemption_length_is_compared_case_folded(self) -> None:
        """A literal exemption tying a case-mismatched declaration exempts the key."""

        class Config(DotEnvConfig):
            env_prefix = "HTTP_"
            extra_ignored_prefixes = frozenset({"http_"})
            port: int = Field(default=1)

        report = inspect_env_vars(
            [Config],
            environ={"http_proxy": "1", "HTTP_typo": "1"},
            read_dotfiles=False,
        )

        assert report.recognized == ()
        assert report.ignored == ("http_proxy",)
        assert [unknown.name for unknown in report.unknown] == ["HTTP_typo"]

    @pytest.mark.parametrize(
        ("declared_prefix", "exemption", "candidate", "expected"),
        [
            ("APP_ß_", "APP_SS", "APP_SS_typo", "unknown"),
            ("APP_SS", "APP_ß", "APP_ß_proxy", "ignored"),
        ],
        ids=["declared-prefix-expands", "exemption-expands"],
    )
    def test_unicode_casefold_expansion_determines_prefix_specificity(
        self,
        declared_prefix: str,
        exemption: str,
        candidate: str,
        expected: Literal["ignored", "unknown"],
    ) -> None:
        """Specificity uses folded lengths when ``ß`` expands to ``ss`` on either side."""

        class Config(DotEnvConfig):
            env_prefix = declared_prefix
            extra_ignored_prefixes = frozenset({exemption})
            port: int = Field(default=1)

        report = inspect_env_vars([Config], environ={candidate: "1"}, read_dotfiles=False)

        assert report.recognized == ()
        if expected == "ignored":
            assert report.ignored == (candidate,)
            assert report.unknown == ()
        else:
            assert report.ignored == ()
            assert [unknown.name for unknown in report.unknown] == [candidate]

    def test_broader_exemption_still_loses_to_a_more_specific_section(self) -> None:
        report = inspect_env_vars(
            [_CloudConfig],
            environ={"CLOUD_ai_typo": "1", "CLOUD_REGION": "eu", "CLOUD_EXTRA": "1"},
            read_dotfiles=False,
        )

        assert report.recognized == ("CLOUD_REGION",)
        assert report.ignored == ("CLOUD_EXTRA",)
        assert [unknown.name for unknown in report.unknown] == ["CLOUD_ai_typo"]


class TestScanReportSources:
    """``EnvScanReport.sources`` attributes every bucketed name to its scanned source(s)."""

    def test_default_report_sources_is_an_empty_read_only_mapping(self) -> None:
        report = EnvScanReport()

        assert report.sources == {}
        assert list(report.sources) == []
        with pytest.raises(TypeError):
            report.sources["APP_PORT"] = ("environ",)  # type: ignore[index]  # ty: ignore[invalid-assignment]  # Runtime immutability check.

    def test_a_passed_dict_is_snapshotted_against_later_mutations(self) -> None:
        environ: dict[str, tuple[EnvVarSource, ...]] = {"APP_PORT": ("environ",)}

        report = EnvScanReport(recognized=("APP_PORT",), sources=environ)
        environ["APP_TYPO"] = ("dotenv",)

        assert dict(report.sources) == {"APP_PORT": ("environ",)}
        with pytest.raises(TypeError):
            report.sources["APP_TYPO"] = ("dotenv",)  # type: ignore[index]  # ty: ignore[invalid-assignment]  # Runtime immutability check.

    def test_non_mapping_sources_is_rejected_with_a_type_name_only(self) -> None:
        with pytest.raises(TypeError, match="sources must be a Mapping, got list") as exc_info:
            EnvScanReport(sources=[("APP_PORT", "hunter2")])  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # Runtime validation check.

        assert "hunter2" not in str(exc_info.value)

    def test_report_stays_hashable_and_compares_sources(self) -> None:
        """The mapping joins equality but not the hash, keeping reports usable as keys."""

        report = EnvScanReport(recognized=("APP_PORT",), sources={"APP_PORT": ("environ",)})
        identical = EnvScanReport(recognized=("APP_PORT",), sources={"APP_PORT": ("environ",)})
        other_sources = EnvScanReport(
            recognized=("APP_PORT",), sources={"APP_PORT": ("dotenv", "environ")}
        )

        assert report == identical
        assert hash(report) == hash(identical)
        assert len({report, identical}) == 1
        assert {report: "scan"}[identical] == "scan"
        assert report != other_sources
        assert report != EnvScanReport(recognized=("APP_PORT",))

    def test_sources_cover_every_bucketed_name_in_canonical_form(self, tmp_path: Path) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            extra_ignored_vars = frozenset({"APP_LEGACY_FLAG"})
            port: int = Field(default=8000)

        layer_values = {
            "APP_PORT": "8000",
            "APP_LEGACY_FLAG": "1",
            "APP_TYPO": "1",
            "APP_FILE_ONLY": "1",
        }
        report = inspect_env_vars(
            [Config],
            dotenv_layer=DotenvLayer(values=layer_values, base_dir=tmp_path, files=()),
            environ={
                "APP_PORT": "8000",
                "APP_LEGACY_FLAG": "1",
                "APP_TYPO": "1",
                "APP_ENV_ONLY": "1",
            },
        )

        # Every bucketed name is attributed, in canonical per-name order.
        assert report.sources == {
            "APP_ENV_ONLY": ("environ",),
            "APP_FILE_ONLY": ("dotenv",),
            "APP_LEGACY_FLAG": ("dotenv", "environ"),
            "APP_PORT": ("dotenv", "environ"),
            "APP_TYPO": ("dotenv", "environ"),
        }

    def test_sources_partitions_exactly_the_scan_buckets(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("APP_SHARED=1\nAPP_FILE_TYPO=1\n")

        report = inspect_env_vars([_AppConfig], env_dir=tmp_path, environ={"APP_ENV_TYPO": "1"})

        bucket_names = (
            set(report.recognized),
            set(report.ignored),
            {unknown.name for unknown in report.unknown},
        )
        assert set(report.sources) == set().union(*bucket_names)
        assert list(report.sources) == sorted(report.sources)
        assert all(report.sources[unknown.name] == unknown.sources for unknown in report.unknown)

    def test_out_of_scope_candidates_never_reach_sources(self) -> None:
        report = inspect_env_vars(
            [_AppConfig],
            environ={"APP_TYPO": "1", "UNRELATED_NAMESPACE": "1"},
            read_dotfiles=False,
        )

        assert set(report.sources) == {"APP_TYPO"}

    def test_sources_keys_use_the_declared_windows_spellings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """On Windows the ambient keys map to the declared spellings ``load()`` reads."""
        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_HOST", "db.internal")

        report = inspect_env_vars([_MixedCasePrefixConfig], read_dotfiles=False)

        assert report.recognized == ("App_HOST",)
        assert report.sources == {"App_HOST": ("environ",)}

    def test_windows_sources_follow_each_classified_spelling(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_HOST", "db.internal")
        layer = DotenvLayer(
            values={"App_HOST": "from-file", "APP_HOST": "uppercase-file"},
            base_dir=tmp_path,
            files=(),
        )

        report = inspect_env_vars([_MixedCasePrefixConfig], dotenv_layer=layer)

        assert report.recognized == ("App_HOST",)
        assert [unknown.name for unknown in report.unknown] == ["APP_HOST"]
        assert report.sources == {
            "APP_HOST": ("dotenv",),
            "App_HOST": ("dotenv", "environ"),
        }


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

    def test_every_declared_fallback_alias_is_recognised(self) -> None:
        class AliasedConfig(DotEnvConfig):
            env_prefix = "APP_"
            api_key: str = Field(default="", alias=["APP_NEW_KEY", "APP_OLD_KEY"])

        reports = find_unknown_env_vars(
            [AliasedConfig], environ={"APP_OLD_KEY": "legacy"}, read_dotfiles=False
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

    def test_optional_nested_section_leaves_are_recognised(self) -> None:
        class OptionalHolder(DotEnvConfig):
            env_prefix = "APP_"
            section: _DatabaseSection | None = Field(default=None)

        reports = find_unknown_env_vars(
            [OptionalHolder],
            environ={"DB_HOST": "db.internal", "DB_PROT": "5432"},
            read_dotfiles=False,
        )

        # `DB_HOST` is a leaf of the optional section, so only the typo remains.
        assert _names(reports) == ["DB_PROT"]

    def test_duplicate_configs_do_not_change_the_report(self) -> None:
        single = find_unknown_env_vars([_AppConfig], environ={"APP_PROT": "1"}, read_dotfiles=False)
        duplicated = find_unknown_env_vars(
            [_AppConfig, _AppConfig], environ={"APP_PROT": "1"}, read_dotfiles=False
        )

        assert duplicated == single


class TestIgnoredPrefixSpecificity:
    """Scans apply Longest-Prefix-Wins precedence between exemptions and sections.

    A broad ``extra_ignored_prefixes`` entry from a class or from the caller
    never hides a typo inside a more-specific declared ``env_prefix``, and
    merging sibling trees keeps every declared prefix for that comparison even
    when one sibling leaves the merged scan unscoped.
    """

    def test_caller_prefix_does_not_shadow_a_more_specific_section(self) -> None:
        reports = find_unknown_env_vars(
            [_CloudAiConfig],
            environ={"CLOUD_AI_ENDPOIT": "1"},
            read_dotfiles=False,
            extra_ignored_prefixes=["CLOUD_"],
        )

        assert _names(reports) == ["CLOUD_AI_ENDPOIT"]

    def test_caller_prefix_still_exempts_its_own_namespace(self) -> None:
        reports = find_unknown_env_vars(
            [_WorkerConfig],
            environ={"WORKER_OTHER": "1"},
            read_dotfiles=False,
            extra_ignored_prefixes=["WORKER_"],
        )

        assert reports == []

    def test_class_prefix_and_its_child_prefix_are_compared_by_length(self) -> None:
        reports = find_unknown_env_vars(
            [_CloudConfig],
            environ={"CLOUD_AI_ENDPOIT": "1", "CLOUD_OTHER": "2"},
            read_dotfiles=False,
        )

        assert _names(reports) == ["CLOUD_AI_ENDPOIT"]

    def test_caller_child_prefix_overrides_a_class_root_prefix(self) -> None:
        reports = find_unknown_env_vars(
            [_CloudConfig],
            environ={"CLOUD_AI_LEGACY_ENDPOINT": "1"},
            read_dotfiles=False,
            extra_ignored_prefixes=["CLOUD_AI_"],
        )

        assert reports == []

    @pytest.mark.parametrize(
        "configs",
        [
            [_UnprefixedConfig, _CloudConfig, _CloudAiConfig],
            [_CloudAiConfig, _CloudConfig, _UnprefixedConfig],
        ],
        ids=["prefixed-last", "prefixed-first"],
    )
    def test_unscoped_merge_keeps_specificity_from_every_sibling(self, configs: list[Any]) -> None:
        """Collapsing the merged scope must not erase the prefixes LPW compares."""
        reports = find_unknown_env_vars(
            configs,
            environ={
                "NAME": "app",
                "CLOUD_AI_ENDPOIT": "1",
                "CLOUD_OTHER": "2",
                "OTHER_KEY": "x",
            },
            read_dotfiles=False,
        )

        assert _names(reports) == ["CLOUD_AI_ENDPOIT", "OTHER_KEY"]

    def test_mixed_root_merge_preserves_bare_scope_and_declared_prefixes(self) -> None:
        class MixedRoot(DotEnvConfig):
            debug: bool = Field(default=False)
            cloud: _CloudConfig = Field(default_factory=_CloudConfig)

        assert MixedRoot.env_prefixes() == frozenset({"CLOUD_", "CLOUD_AI_"})

        single = find_unknown_env_vars(
            [MixedRoot],
            environ={
                "DEBG": "1",
                "CLOUD_AI_ENDPOIT": "1",
                "CLOUD_OTHER": "2",
            },
            read_dotfiles=False,
        )
        merged = find_unknown_env_vars(
            [MixedRoot, _AppConfig],
            environ={
                "DEBG": "1",
                "APP_TYPO": "1",
                "CLOUD_AI_ENDPOIT": "1",
                "CLOUD_OTHER": "2",
            },
            read_dotfiles=False,
        )

        assert _names(single) == ["CLOUD_AI_ENDPOIT", "DEBG"]
        assert _names(merged) == ["APP_TYPO", "CLOUD_AI_ENDPOIT", "DEBG"]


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

    def test_explicit_read_dotfiles_true_beats_a_dotfile_reading_env_var(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DOTENV_READ_DOTFILES", "false")
        (tmp_path / ".env").write_text("APP_PROT=9090\n", encoding="utf-8")

        reports = find_unknown_env_vars(
            [_AppConfig],
            env_dir=tmp_path,
            read_dotfiles=True,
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

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("APP_", ()),
            ("app_", ()),
            ("APP_PR", ("APP_PORT",)),
            ("APP_P", ()),
        ],
        ids=["empty-prefix", "lowercase-empty-prefix", "suffix-near-miss", "suffix-too-distant"],
    )
    def test_suggestions_use_the_documented_similarity_cutoff(
        self, name: str, expected: tuple[str, ...]
    ) -> None:
        # Only the suffix is scored: APP_PR's "pr" scores 0.667 against "port"
        # and clears the 0.6 cutoff, while APP_P's "p" scores 0.4 and does not.
        # An empty suffix is the prefix itself and has nothing to compare.
        reports = find_unknown_env_vars([_AppConfig], environ={name: "1"}, read_dotfiles=False)

        assert reports[0].suggestions == expected

    def test_shared_prefix_stem_does_not_inflate_matches(self) -> None:
        # Both names share the TASKQ_ stem with every declared name; comparing
        # the suffixes keeps the unrelated one out and the real typo in.
        reports = find_unknown_env_vars(
            [_TaskQueueConfig],
            environ={"TASKQ_BOGUS_VAR": "1", "TASKQ_LOG_LEVL": "debug"},
            read_dotfiles=False,
        )

        assert {report.name: report.suggestions for report in reports} == {
            "TASKQ_BOGUS_VAR": (),
            "TASKQ_LOG_LEVL": ("TASKQ_LOG_LEVEL",),
        }

    def test_case_mismatched_name_suggests_the_declared_spelling(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig], environ={"app_port": "1"}, read_dotfiles=False
        )

        assert reports[0].suggestions == ("APP_PORT",)

    def test_nested_prefix_does_not_fall_back_to_an_ancestor(self) -> None:
        # Longest-prefix matching strips APP_TELEMETRY_, leaving "port", which
        # does not match the section's only suffix ("otlp_url"). Retrying under
        # ancestor APP_ would compare "telemetry_port" against
        # "telemetry_otlp_url" and falsely suggest APP_TELEMETRY_OTLP_URL.
        reports = find_unknown_env_vars(
            [_TelemetryRootConfig], environ={"APP_TELEMETRY_PORT": "1"}, read_dotfiles=False
        )

        assert reports[0].suggestions == ()

    def test_prefixed_typo_matches_a_more_specific_prefix_under_the_root(self) -> None:
        reports = find_unknown_env_vars(
            [_TelemetryRootConfig], environ={"APP_OTLP_URL": "1"}, read_dotfiles=False
        )

        assert reports[0].suggestions == ("APP_TELEMETRY_OTLP_URL",)

    def test_prefixed_typo_falls_back_to_an_unprefixed_alias(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig], environ={"APP_API_BASE_URL": "1"}, read_dotfiles=False
        )

        assert reports[0].suggestions == ("API_BASE_URL",)

    def test_prefixed_typo_never_suggests_another_trees_prefix(self) -> None:
        class Worker(DotEnvConfig):
            env_prefix = "WORKER_"
            port: int = Field(default=8000)

        reports = find_unknown_env_vars(
            [_AppConfig, Worker], environ={"APP_PROT": "1"}, read_dotfiles=False
        )

        assert reports[0].suggestions == ("APP_PORT",)

    def test_collisions_prefer_the_same_prefix_then_the_declared_name(self) -> None:
        class Colliding(DotEnvConfig):
            env_prefix = "APP_"
            port: int = Field(default=8000)
            bare_port: int = Field(default=0, alias="PORT")
            upper_tier: str = Field(default="", alias="APP_TIER")
            lower_tier: str = Field(default="", alias="app_tier")

        reports = find_unknown_env_vars(
            [Colliding],
            environ={"APP_PR": "1", "APP_TIER_TYPO": "1"},
            read_dotfiles=False,
        )

        assert {report.name: report.suggestions for report in reports} == {
            "APP_PR": ("APP_PORT", "PORT"),
            "APP_TIER_TYPO": ("APP_TIER", "app_tier"),
        }

    def test_unscoped_alias_typo_suggests_the_declared_name(self) -> None:
        reports = find_unknown_env_vars(
            [_AppConfig, _UnprefixedConfig],
            environ={"api_base_ur": "https://example.com"},
            read_dotfiles=False,
        )

        assert reports[0].suggestions == ("API_BASE_URL",)

    def test_unscoped_prefix_typos_suggest_the_declared_name(self) -> None:
        # An unscoped sibling widens the scan, so a name whose own prefix is
        # misspelled matches no declared prefix and is compared by full name.
        app_port = find_unknown_env_vars(
            [_AppConfig, _UnprefixedConfig], environ={"AP_PORT": "1"}, read_dotfiles=False
        )
        service_port = find_unknown_env_vars(
            [_NamedServiceConfig, _UnprefixedConfig],
            environ={"MY_SERVCE_PORT": "1"},
            read_dotfiles=False,
        )

        assert app_port[0].name == "AP_PORT"
        assert app_port[0].suggestions[0] == "APP_PORT"
        assert service_port[0].name == "MY_SERVCE_PORT"
        assert service_port[0].suggestions[0] == "MY_SERVICE_PORT"

    def test_casefolded_prefix_slicing_stays_unicode_safe(self) -> None:
        # STRAßE_ casefolds to strasse_, one character longer: the suffix is
        # sliced from the folded name by the folded prefix length.
        reports = find_unknown_env_vars(
            [_CasefoldPrefixConfig], environ={"STRASSE_PROT": "1"}, read_dotfiles=False
        )

        assert reports[0].suggestions == ("STRAßE_PORT",)

    def test_colliding_names_still_respect_the_suggestion_cap(self) -> None:
        class Colliding(DotEnvConfig):
            env_prefix = "APP_"
            port: int = Field(default=8000)
            mixed_port: int = Field(default=0, alias="App_Port")
            bare_port: int = Field(default=0, alias="PORT")
            lower_bare_port: int = Field(default=0, alias="port")

        reports = find_unknown_env_vars([Colliding], environ={"APP_PR": "1"}, read_dotfiles=False)

        assert reports[0].suggestions == ("APP_PORT", "App_Port", "PORT")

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


class TestIgnoredSuggestions:
    """Exact-ignored names join the suggestion pool only when the caller opts in."""

    def test_default_pool_still_excludes_exact_ignored_names(self) -> None:
        report = inspect_env_vars(
            [_IgnoredSuggestionConfig], environ={"APP_PROT": "1"}, read_dotfiles=False
        )

        assert report.unknown[0].suggestions == ("APP_PORT",)

    def test_class_and_caller_exact_ignores_are_suggested_even_when_unset(self) -> None:
        report = inspect_env_vars(
            [_IgnoredSuggestionConfig],
            environ={"APP_PROT": "1"},
            read_dotfiles=False,
            extra_ignored_vars=["APP_PROC"],
            include_ignored_in_suggestions=True,
        )

        # APP_PROD and APP_PROC are declared exemptions, not present variables.
        assert set(report.unknown[0].suggestions) == {"APP_PORT", "APP_PROD", "APP_PROC"}

    def test_declared_names_outrank_ignored_names_on_a_shared_key(self) -> None:
        class Colliding(DotEnvConfig):
            env_prefix = "APP_"
            extra_ignored_vars = frozenset({"App_Port"})
            port: int = Field(default=8000)

        report = inspect_env_vars(
            [Colliding],
            environ={"APP_PR": "1"},
            read_dotfiles=False,
            include_ignored_in_suggestions=True,
        )

        assert report.unknown[0].suggestions == ("APP_PORT", "App_Port")

    def test_prefix_exemptions_never_become_suggestions(self) -> None:
        class PrefixOnly(DotEnvConfig):
            env_prefix = "APP_"
            extra_ignored_prefixes = frozenset({"APP_PRO_"})
            port: int = Field(default=8000)

        report = inspect_env_vars(
            [PrefixOnly],
            environ={"APP_POR": "1"},
            read_dotfiles=False,
            include_ignored_in_suggestions=True,
        )

        # APP_POR is not exempted (the exemption requires the trailing
        # underscore), and the exemption itself names no complete variable, so
        # only the declared field can be suggested.
        assert report.unknown[0].suggestions == ("APP_PORT",)

    def test_declared_name_that_is_also_ignored_appears_once(self) -> None:
        class DeclaredAndIgnored(DotEnvConfig):
            env_prefix = "APP_"
            extra_ignored_vars = frozenset({"APP_PORT"})
            port: int = Field(default=8000)

        report = inspect_env_vars(
            [DeclaredAndIgnored],
            environ={"APP_PR": "1"},
            read_dotfiles=False,
            include_ignored_in_suggestions=True,
        )

        assert report.unknown[0].suggestions == ("APP_PORT",)

    def test_opt_in_changes_only_suggestions_not_membership(self) -> None:
        environ = {"APP_PROT": "1", "APP_PROD": "1"}

        default = find_unknown_env_vars(
            [_IgnoredSuggestionConfig], environ=environ, read_dotfiles=False
        )
        opted_in = find_unknown_env_vars(
            [_IgnoredSuggestionConfig],
            environ=environ,
            read_dotfiles=False,
            include_ignored_in_suggestions=True,
        )

        assert _names(opted_in) == _names(default) == ["APP_PROT"]
        assert "APP_PROD" not in default[0].suggestions
        assert "APP_PROD" in opted_in[0].suggestions


class TestInputValidation:
    """Invalid arguments fail fast with the documented type, before any I/O.

    Every case points ``env_dir`` at a directory that does not exist: a scan
    that read dotfiles first would raise ``FileNotFoundError`` instead.
    """

    @pytest.mark.parametrize(
        "value",
        [1, 0, "true", None, {"SECRET": "hunter2"}],
        ids=["int", "zero", "string", "none", "dict"],
    )
    def test_include_suggestions_must_be_a_bool(self, value: object, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="include_suggestions must be a bool") as exc_info:
            # Deliberately invalid: exercises the runtime guard.
            find_unknown_env_vars(
                [],
                env_dir=tmp_path / "missing",
                include_suggestions=value,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

        assert type(value).__name__ in str(exc_info.value)
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize(
        "value",
        [1, 0, "true", None],
        ids=["int", "zero", "string", "none"],
    )
    def test_include_ignored_in_suggestions_must_be_a_bool(
        self, value: object, tmp_path: Path
    ) -> None:
        with pytest.raises(TypeError, match="include_ignored_in_suggestions must be a bool"):
            # Deliberately invalid: exercises the runtime guard.
            inspect_env_vars(
                [],
                env_dir=tmp_path / "missing",
                include_ignored_in_suggestions=value,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    def test_find_unknown_env_vars_also_rejects_a_non_bool_ignored_flag(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(TypeError, match="include_ignored_in_suggestions must be a bool"):
            # Deliberately invalid: the delegator shares the inspector's guard.
            find_unknown_env_vars(
                [_AppConfig],
                env_dir=tmp_path / "missing",
                include_ignored_in_suggestions="true",  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    @pytest.mark.parametrize(
        "configs",
        [[], [_AppConfig]],
        ids=["empty-configs", "configured"],
    )
    def test_ignored_suggestions_require_suggestions_before_any_io(
        self, configs: list[type[DotEnvConfig]], tmp_path: Path
    ) -> None:
        with pytest.raises(ValueError, match="include_ignored_in_suggestions=True contradicts"):
            inspect_env_vars(
                configs,
                env_dir=tmp_path / "missing",
                include_suggestions=False,
                include_ignored_in_suggestions=True,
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
    @pytest.mark.parametrize(
        "bad_entry",
        [5, {"SECRET": "hunter2"}],
        ids=["int", "dict"],
    )
    def test_non_string_ignore_entry_is_rejected(
        self, name: str, bad_entry: object, tmp_path: Path
    ) -> None:
        with pytest.raises(TypeError, match=f"{name} entries must be str") as exc_info:
            _scan_with_ignore_argument(name, ["APP_X", bad_entry], tmp_path)

        assert type(bad_entry).__name__ in str(exc_info.value)
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize("name", ["extra_ignored_vars", "extra_ignored_prefixes"])
    @pytest.mark.parametrize("entry", ["", "   "], ids=["empty", "whitespace"])
    def test_blank_ignore_entry_is_rejected(self, name: str, entry: str, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=f"{name} entries must be non-empty"):
            _scan_with_ignore_argument(name, [entry], tmp_path)

    @pytest.mark.parametrize(
        "configs",
        [[], [_CyclicConfigRoot]],
        ids=["empty-configs", "cyclic-configs"],
    )
    def test_non_record_params_is_rejected_before_configs_are_materialized(
        self, configs: list[type[DotEnvConfig]], tmp_path: Path
    ) -> None:
        # A cyclic tree would fail its schema walk and an empty tree returns
        # early; the record's type must be rejected before either.
        with pytest.raises(TypeError, match="params must be a LoadParams instance or None"):
            inspect_env_vars(
                configs,
                env_dir=tmp_path / "missing",
                params=5,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    def test_non_record_params_does_not_consume_configs(self, tmp_path: Path) -> None:
        consumed = False

        def configs() -> Iterator[type[DotEnvConfig]]:
            nonlocal consumed
            consumed = True
            yield _AppConfig

        with pytest.raises(TypeError, match="params must be a LoadParams"):
            inspect_env_vars(
                configs(),
                env_dir=tmp_path / "missing",
                params=5,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

        assert consumed is False

    def test_non_record_params_never_echoes_its_values(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="params must be a LoadParams") as exc_info:
            find_unknown_env_vars(
                [_AppConfig],
                env_dir=tmp_path / "missing",
                params={"APP_SECRET": "hunter2"},  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

        assert "dict" in str(exc_info.value)
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_params_type_check_follows_boolean_flag_validation(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="include_suggestions must be a bool"):
            inspect_env_vars(
                [],
                env_dir=tmp_path / "missing",
                include_suggestions=1,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
                params=5,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    def test_params_type_check_follows_ignore_entry_validation(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="extra_ignored_prefixes entries must be non-empty"):
            inspect_env_vars(
                [],
                env_dir=tmp_path / "missing",
                extra_ignored_prefixes=[""],
                params=5,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    def test_params_type_check_precedes_environ_validation(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="params must be a LoadParams"):
            inspect_env_vars(
                [],
                env_dir=tmp_path / "missing",
                params=5,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
                environ=["hunter2"],  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    def test_params_type_check_precedes_dotenv_layer_validation(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="params must be a LoadParams"):
            inspect_env_vars(
                [],
                env_dir=tmp_path / "missing",
                params=5,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
                dotenv_layer={"APP_SECRET": "hunter2"},  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    @pytest.mark.parametrize(
        ("kwargs", "error_type", "match"),
        [
            (
                {"include_suggestions": 1, "include_ignored_in_suggestions": "yes"},
                TypeError,
                "include_suggestions must be a bool",
            ),
            (
                {"include_suggestions": False, "include_ignored_in_suggestions": "yes"},
                TypeError,
                "include_ignored_in_suggestions must be a bool",
            ),
            (
                {
                    "include_suggestions": False,
                    "include_ignored_in_suggestions": True,
                    "extra_ignored_vars": [""],
                },
                ValueError,
                "include_ignored_in_suggestions=True contradicts",
            ),
            (
                {"extra_ignored_vars": [""], "extra_ignored_prefixes": [""]},
                ValueError,
                "extra_ignored_vars entries must be non-empty",
            ),
            (
                {"environ": [], "dotenv_layer": {}},
                TypeError,
                "environ must be a Mapping",
            ),
            (
                {"dotenv_layer": {}, "read_dotfiles": False},
                TypeError,
                "dotenv_layer must be a DotenvLayer",
            ),
            (
                {
                    "dotenv_layer": DotenvLayer(values={}, base_dir=Path(), files=()),
                    "read_dotfiles": False,
                    "environ": {},
                    "read_environ": False,
                },
                ValueError,
                "read_dotfiles=False contradicts dotenv_layer",
            ),
        ],
        ids=[
            "suggestion-flags",
            "ignored-flag-before-conflict",
            "conflict-before-ignore-entries",
            "ignore-variables-before-prefixes",
            "environ-before-layer",
            "layer-before-conflict",
            "layer-conflict-before-environ-conflict",
        ],
    )
    def test_boundary_validation_uses_documented_order(
        self,
        kwargs: dict[str, Any],
        error_type: type[BaseException],
        match: str,
        tmp_path: Path,
    ) -> None:
        with pytest.raises(error_type, match=match):
            inspect_env_vars([], env_dir=tmp_path / "missing", **kwargs)

    def test_non_mapping_environ_is_rejected_without_echoing_values(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="environ must be a Mapping") as exc_info:
            # Deliberately invalid: exercises the runtime guard.
            find_unknown_env_vars(
                [_AppConfig],
                env_dir=tmp_path / "missing",
                environ=["hunter2"],  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize("key", [b"APP_PORT", 1], ids=["bytes", "int"])
    def test_non_string_environ_key_is_rejected(self, key: object, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="environ keys must be str"):
            # Deliberately a non-str key (os.environb is the realistic case).
            find_unknown_env_vars(
                [_AppConfig],
                env_dir=tmp_path / "missing",
                environ={key: "1"},  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            )

    def test_environ_values_are_not_inspected(self, tmp_path: Path) -> None:
        """The scan reports names only, so it must not read values at all."""

        class NamesOnlyMapping(Mapping[str, object]):
            def __iter__(self) -> Iterator[str]:
                return iter(("APP_PORT",))

            def __len__(self) -> int:
                return 1

            def __getitem__(self, key: str) -> object:
                raise AssertionError(f"a names-only scan read {key}")

        report = inspect_env_vars(
            [_AppConfig],
            env_dir=tmp_path / "missing",
            read_dotfiles=False,
            environ=NamesOnlyMapping(),  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        )

        assert report.recognized == ("APP_PORT",)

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

        assert_secret_absent_from_chain(exc_info.value, "hunter2")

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

    def test_empty_configs_returns_an_empty_report_without_reading(self, tmp_path: Path) -> None:
        report = inspect_env_vars([], env_dir=tmp_path / "missing")

        assert report == EnvScanReport()
        assert report.recognized == report.ignored == report.unknown == ()

    def test_cyclic_config_is_rejected_before_io(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="cyclic nested configuration"):
            find_unknown_env_vars([_CyclicConfigRoot], env_dir=tmp_path / "missing")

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

    def test_mixed_selector_and_default_env_root_rejects_ambiguous_scan(
        self, tmp_path: Path
    ) -> None:
        """Mixing a declared selector with a selector-less root rejects an ambiguous cascade."""

        class Selected(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            port: int = Field(default=8000)

        class DefaultEnv(DotEnvConfig):
            env_prefix = "WORKER_"
            extra_policy = "forbid"
            queue: str = Field(default="jobs")

        with pytest.raises(ValueError, match="conflicting env_selector_var") as exc_info:
            find_unknown_env_vars(
                [Selected, DefaultEnv], env_dir=tmp_path / "missing", read_environ=False
            )

        message = str(exc_info.value)
        assert "APP_ENVIRONMENT" in message
        assert "ENV (default)" in message
        assert "env=" in message

    def test_explicit_env_settles_mixed_selector_and_default_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Selected(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            port: int = Field(default=8000)

        class DefaultEnv(DotEnvConfig):
            env_prefix = "WORKER_"
            queue: str = Field(default="jobs")

        (tmp_path / ".env.prod").write_text("WORKER_TYPO=1\n")
        monkeypatch.setenv("APP_ENVIRONMENT", "dev")
        monkeypatch.setenv("ENV", "staging")

        reports = find_unknown_env_vars(
            [Selected, DefaultEnv], env="prod", env_dir=tmp_path, read_environ=False
        )

        assert _names(reports) == ["WORKER_TYPO"]

    def test_explicit_env_selector_var_env_agrees_with_selectorless_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class ExplicitEnv(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "ENV"
            port: int = Field(default=8000)

        class DefaultEnv(DotEnvConfig):
            env_prefix = "WORKER_"
            queue: str = Field(default="jobs")

        (tmp_path / ".env.prod").write_text("APP_PROT=1\n")
        monkeypatch.setenv("ENV", "prod")

        reports = find_unknown_env_vars(
            [ExplicitEnv, DefaultEnv], env_dir=tmp_path, read_environ=False
        )

        assert _names(reports) == ["APP_PROT"]

    def test_conflicting_selectors_do_not_block_scans_that_skip_the_cascade(
        self, tmp_path: Path
    ) -> None:
        """When no cascade is read (read_dotfiles=False or dotenv_layer), selectors don't conflict."""

        class First(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            port: int = Field(default=8000)

        class Second(DotEnvConfig):
            env_prefix = "WORKER_"
            env_selector_var = "WORKER_ENVIRONMENT"
            queue: str = Field(default="jobs")

        class DefaultEnv(DotEnvConfig):
            env_prefix = "DB_"
            host: str = Field(default="localhost")

        env_only = find_unknown_env_vars(
            [First, Second, DefaultEnv],
            environ={"APP_PROT": "1"},
            read_dotfiles=False,
        )
        assert _names(env_only) == ["APP_PROT"]

        layer = DotenvLayer(values={"WORKER_TYPO": "1"}, base_dir=tmp_path, files=())
        layer_only = find_unknown_env_vars(
            [First, Second, DefaultEnv],
            dotenv_layer=layer,
            read_environ=False,
        )
        assert _names(layer_only) == ["WORKER_TYPO"]

    def test_invalid_custom_selector_is_ignored_when_scan_skips_the_cascade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No-cascade scans never consult or validate a root's custom env_selector_var."""

        class First(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENV"
            port: int = Field(default=8000)

        class Second(DotEnvConfig):
            env_prefix = "WORKER_"
            env_selector_var = "APP_ENV"
            queue: str = Field(default="jobs")

        monkeypatch.setenv("APP_ENV", "bad!")
        layer = DotenvLayer(values={"APP_PROT": "1"}, base_dir=tmp_path, files=())

        for roots in ([First], [First, Second]):
            env_only = find_unknown_env_vars(
                roots,
                environ={"APP_PROT": "1"},
                read_dotfiles=False,
            )
            assert _names(env_only) == ["APP_PROT"]

            layer_only = find_unknown_env_vars(
                roots,
                dotenv_layer=layer,
                read_environ=False,
            )
            assert _names(layer_only) == ["APP_PROT"]

        # Explicit invalid env= is still validated even when no cascade is read.
        with pytest.raises(ValueError, match="Invalid environment name"):
            find_unknown_env_vars(
                [First, Second],
                env="../prod",
                environ={"APP_PORT": "8000"},
                read_dotfiles=False,
            )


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

    def test_rejection_never_suggests_the_class_level_scope_setting(self, tmp_path: Path) -> None:
        """The scan owns its sources, so it points at them, not at a class knob."""
        with pytest.raises(ValueError, match="has no env_prefix") as exc_info:
            find_unknown_env_vars([_UnprefixedConfig], env_dir=tmp_path / "missing")

        assert "extra_policy_scope" not in str(exc_info.value)

    def test_dotenv_scoped_class_is_still_scanned_in_the_ambient_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A class's `extra_policy_scope` narrows its own load, not this scan."""

        class DotenvOnly(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            extra_policy_scope = "dotenv"
            port: int = Field(default=1)

        monkeypatch.setenv("APP_PROT", "9090")

        reports = find_unknown_env_vars([DotenvOnly], read_dotfiles=False)

        assert [report.name for report in reports] == ["APP_PROT"]

    def test_dotenv_scope_does_not_relax_the_ambient_scan_scope_guard(self) -> None:
        class DotenvOnly(DotEnvConfig):
            extra_policy_scope = "dotenv"
            name: str = Field(default="app")

        with pytest.raises(ValueError, match="has no env_prefix") as exc_info:
            find_unknown_env_vars([DotenvOnly], read_dotfiles=False)

        assert "extra_policy_scope" not in str(exc_info.value)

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


class TestReusedLoadParams:
    """``params=`` reuses a resolved record instead of re-reading ambient knobs."""

    def test_record_supplies_every_omitted_knob(self, tmp_path: Path) -> None:
        (tmp_path / ".env.dev").write_text("APP_DEV_ONLY=1\n")
        (tmp_path / ".env.dev.local").write_text("APP_LOCAL_ONLY=1\n")
        (tmp_path / ".env.prod").write_text("APP_PROD_ONLY=1\n")

        reports = find_unknown_env_vars(
            [_AppConfig], params=_load_params(tmp_path, load_local=True)
        )

        assert _names(reports) == ["APP_DEV_ONLY", "APP_LOCAL_ONLY"]

    def test_explicit_env_wins_over_the_record(self, tmp_path: Path) -> None:
        (tmp_path / ".env.dev").write_text("APP_DEV_ONLY=1\n")
        (tmp_path / ".env.prod").write_text("APP_PROD_ONLY=1\n")

        reports = find_unknown_env_vars(
            [_AppConfig], params=_load_params(tmp_path, env="prod"), env="dev"
        )

        assert _names(reports) == ["APP_DEV_ONLY"]

    def test_explicit_env_dir_wins_over_the_record(self, tmp_path: Path) -> None:
        recorded_dir = tmp_path / "recorded"
        recorded_dir.mkdir()
        (recorded_dir / ".env.dev").write_text("APP_RECORDED=1\n")
        (tmp_path / ".env.dev").write_text("APP_EXPLICIT=1\n")

        reports = find_unknown_env_vars(
            [_AppConfig], params=_load_params(recorded_dir), env_dir=tmp_path
        )

        assert _names(reports) == ["APP_EXPLICIT"]

    def test_recorded_read_dotfiles_false_is_honoured(self, tmp_path: Path) -> None:
        (tmp_path / ".env.dev").write_text("APP_FILE=1\n")
        params = _load_params(tmp_path, read_dotfiles=False)

        reports = find_unknown_env_vars([_AppConfig], params=params, environ={"APP_FROM_ENV": "1"})

        assert _names(reports) == ["APP_FROM_ENV"]

    def test_explicit_read_dotfiles_wins_over_the_record(self, tmp_path: Path) -> None:
        (tmp_path / ".env.dev").write_text("APP_FILE=1\n")
        params = _load_params(tmp_path, read_dotfiles=False)

        reports = find_unknown_env_vars([_AppConfig], params=params, read_dotfiles=True)

        assert _names(reports) == ["APP_FILE"]

    def test_explicit_read_dotfiles_false_wins_over_the_record(self, tmp_path: Path) -> None:
        (tmp_path / ".env.dev").write_text("APP_FILE=1\n")
        params = _load_params(tmp_path, read_dotfiles=True)

        reports = find_unknown_env_vars([_AppConfig], params=params, read_dotfiles=False)

        assert reports == []

    def test_explicit_load_local_wins_over_the_record(self, tmp_path: Path) -> None:
        (tmp_path / ".env.dev").write_text("APP_BASE=1\n")
        (tmp_path / ".env.dev.local").write_text("APP_LOCAL_ONLY=1\n")
        params = _load_params(tmp_path, load_local=False)

        from_record = find_unknown_env_vars([_AppConfig], params=params)
        explicit = find_unknown_env_vars([_AppConfig], params=params, load_local=True)

        assert _names(from_record) == ["APP_BASE"]
        assert _names(explicit) == ["APP_BASE", "APP_LOCAL_ONLY"]

    def test_explicit_load_local_false_wins_over_the_record(self, tmp_path: Path) -> None:
        (tmp_path / ".env.dev").write_text("APP_BASE=1\n")
        (tmp_path / ".env.dev.local").write_text("APP_LOCAL_ONLY=1\n")
        params = _load_params(tmp_path, load_local=True)

        reports = find_unknown_env_vars([_AppConfig], params=params, load_local=False)

        assert _names(reports) == ["APP_BASE"]

    def test_explicit_read_environ_wins_over_the_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("APP_AMBIENT", "1")
        params = _load_params(tmp_path, read_dotfiles=False, read_environ=False)

        reports = find_unknown_env_vars([_AppConfig], params=params, read_environ=True)

        assert _names(reports) == ["APP_AMBIENT"]

    def test_explicit_read_environ_false_wins_over_the_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("APP_AMBIENT", "1")
        params = _load_params(tmp_path, read_dotfiles=False, read_environ=True)

        reports = find_unknown_env_vars([_AppConfig], params=params, read_environ=False)

        assert reports == []

    @pytest.mark.parametrize(
        ("read_environ", "expected"),
        [(False, []), (True, ["APP_AMBIENT"])],
        ids=["disabled", "enabled"],
    )
    def test_recorded_read_environ_is_honoured(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        read_environ: bool,
        expected: list[str],
    ) -> None:
        monkeypatch.setenv("APP_AMBIENT", "1")
        params = _load_params(tmp_path, read_dotfiles=False, read_environ=read_environ)

        reports = find_unknown_env_vars([_AppConfig], params=params)

        assert _names(reports) == expected

    def test_supplied_layer_beats_a_recorded_read_dotfiles_false(self, tmp_path: Path) -> None:
        layer = DotenvLayer(values={"APP_FROM_LAYER": "1"}, base_dir=tmp_path, files=())

        reports = find_unknown_env_vars(
            [_AppConfig],
            params=_load_params(tmp_path, read_dotfiles=False),
            dotenv_layer=layer,
        )

        assert _names(reports) == ["APP_FROM_LAYER"]

    def test_explicit_read_dotfiles_false_still_contradicts_a_layer(self, tmp_path: Path) -> None:
        layer = DotenvLayer(values={"APP_FROM_LAYER": "1"}, base_dir=tmp_path, files=())

        with pytest.raises(ValueError, match="read_dotfiles=False contradicts dotenv_layer"):
            find_unknown_env_vars(
                [_AppConfig],
                params=_load_params(tmp_path, read_dotfiles=False),
                read_dotfiles=False,
                dotenv_layer=layer,
            )

    def test_supplied_mapping_beats_a_recorded_read_environ_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("APP_AMBIENT", "1")

        reports = find_unknown_env_vars(
            [_AppConfig],
            params=_load_params(tmp_path, read_dotfiles=False, read_environ=False),
            environ={"APP_FROM_ENV": "1"},
        )

        assert _names(reports) == ["APP_FROM_ENV"]

    def test_empty_supplied_mapping_never_falls_back_to_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("APP_AMBIENT", "1")

        report = inspect_env_vars(
            [_AppConfig],
            params=_load_params(tmp_path, read_dotfiles=False, read_environ=False),
            environ={},
        )

        assert report == EnvScanReport()

    def test_explicit_read_environ_false_still_contradicts_a_mapping(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="read_environ=False contradicts environ"):
            find_unknown_env_vars(
                [_AppConfig],
                params=_load_params(tmp_path, read_dotfiles=False),
                read_environ=False,
                environ={},
            )

    def test_invalid_recorded_env_is_rejected_before_scope_checks_and_io(
        self, tmp_path: Path
    ) -> None:
        # The missing directory and the unscoped root would each fail later; the
        # recorded environment name must fail first.
        params = _load_params(tmp_path / "missing", env="bad!", read_environ=True)

        with pytest.raises(ValueError, match="Invalid environment name"):
            find_unknown_env_vars([_UnprefixedConfig], params=params)

    def test_unresolved_record_env_is_rejected_without_reading_ambient_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        params = LoadParams(
            env=None,  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]  # A hand-built record can be unresolved.
            override=False,
            env_dir=tmp_path,
            read_dotfiles=False,
            read_environ=False,
            load_local=False,
        )
        ambient_reads: list[str] = []

        def read_ambient(name: str, default: str | None = None) -> str | None:
            ambient_reads.append(name)
            return "prod"

        monkeypatch.setattr("dotenvmodel.loading.os.getenv", read_ambient)

        with pytest.raises(ValueError, match="Invalid environment name"):
            find_unknown_env_vars([_AppConfig], params=params)

        assert ambient_reads == []

    @pytest.mark.parametrize(
        "field_name",
        ["env_dir", "override", "read_dotfiles", "read_environ", "load_local"],
    )
    def test_unresolved_record_knob_is_rejected_without_reading_ambient_env(
        self,
        field_name: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        params = dataclasses.replace(
            _load_params(tmp_path, read_dotfiles=field_name != "env_dir"),
            **{field_name: None},
        )
        ambient_reads: list[str] = []

        def read_ambient(name: str, default: str | None = None) -> str | None:
            ambient_reads.append(name)
            return "prod"

        monkeypatch.setattr("dotenvmodel.loading.os.getenv", read_ambient)

        with pytest.raises(ValueError, match=f"LoadParams.{field_name}"):
            find_unknown_env_vars([_AppConfig], params=params)

        assert ambient_reads == []

    def test_explicit_env_overrides_an_invalid_recorded_env(self, tmp_path: Path) -> None:
        (tmp_path / ".env.prod").write_text("APP_PROT=1\n")

        reports = find_unknown_env_vars(
            [_AppConfig], params=_load_params(tmp_path, env="bad!"), env="prod"
        )

        assert _names(reports) == ["APP_PROT"]

    def test_relative_recorded_env_dir_is_made_absolute(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / ".env.dev").write_text("APP_FILE=1\n")
        monkeypatch.chdir(tmp_path)

        reports = find_unknown_env_vars([_AppConfig], params=_load_params(Path("config")))

        assert _names(reports) == ["APP_FILE"]

    def test_relative_explicit_env_dir_is_made_absolute(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / ".env.dev").write_text("APP_EXPLICIT=1\n")
        monkeypatch.chdir(tmp_path)

        reports = find_unknown_env_vars(
            [_AppConfig],
            params=_load_params(tmp_path / "missing"),
            env_dir=Path("config"),
        )

        assert _names(reports) == ["APP_EXPLICIT"]

    def test_record_settles_conflicting_class_selectors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class First(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            port: int = Field(default=8000)

        class Second(DotEnvConfig):
            env_prefix = "WORKER_"
            env_selector_var = "WORKER_ENVIRONMENT"
            queue: str = Field(default="jobs")

        (tmp_path / ".env.prod").write_text("APP_PROT=1\nWORKER_TYPO=1\n")
        monkeypatch.setenv("APP_ENVIRONMENT", "bad!")
        monkeypatch.setenv("WORKER_ENVIRONMENT", "bad!")

        reports = find_unknown_env_vars([First, Second], params=_load_params(tmp_path, env="prod"))

        assert _names(reports) == ["APP_PROT", "WORKER_TYPO"]

    def test_record_never_reads_or_warns_on_malformed_ambient_knobs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Every ambient tier would either raise or flip the result if read: an
        # invalid ENV name, a missing DOTENV_DIR, and unparseable DOTENV_*
        # booleans that would each log a warning.
        for name in (
            "ENV",
            "DOTENV_OVERRIDE",
            "DOTENV_READ_DOTFILES",
            "DOTENV_READ_ENVIRON",
            "DOTENV_LOAD_LOCAL",
        ):
            monkeypatch.setenv(name, "hunter2!")
        monkeypatch.setenv("DOTENV_DIR", str(tmp_path / "missing"))
        (tmp_path / ".env.dev").write_text("APP_FILE=1\n")

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            reports = find_unknown_env_vars([_AppConfig], params=_load_params(tmp_path))

        assert _names(reports) == ["APP_FILE"]
        assert "Invalid boolean value" not in caplog.text
        assert "hunter2!" not in caplog.text

    def test_loaded_with_record_matches_explicit_scan_after_selector_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Config(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENV"
            port: int = Field(default=8000)

        (tmp_path / ".env.staging").write_text("APP_PORT=8080\nAPP_PROT=9000\n")
        (tmp_path / ".env.prod").write_text("APP_PORT=443\nAPP_PROD_ONLY=1\n")
        monkeypatch.setenv("APP_ENV", "staging")

        config = Config.load(env_dir=tmp_path, read_environ=False)
        recorded = config.loaded_with()
        assert recorded is not None
        assert recorded.env == "staging"

        # Mutate both the custom selector and ambient ENV after loading;
        # scanning with the recorded LoadParams must stay pinned to staging.
        monkeypatch.setenv("APP_ENV", "prod")
        monkeypatch.setenv("ENV", "prod")

        report_from_record = inspect_env_vars([Config], params=recorded)
        unknown_from_record = find_unknown_env_vars([Config], params=recorded)
        explicit_report = inspect_env_vars(
            [Config], env="staging", env_dir=tmp_path, read_environ=False
        )
        explicit_unknown = find_unknown_env_vars(
            [Config], env="staging", env_dir=tmp_path, read_environ=False
        )

        assert report_from_record == explicit_report
        assert unknown_from_record == explicit_unknown
        assert _names(unknown_from_record) == ["APP_PROT"]

    def test_resolve_load_params_preserves_derived_test_defaults(self, tmp_path: Path) -> None:
        (tmp_path / ".env.test").write_text("APP_PORT=8080\nAPP_TEST_ONLY=1\n")
        (tmp_path / ".env.test.local").write_text("APP_LOCAL_ONLY=1\n")

        params = resolve_load_params(env="test", env_dir=tmp_path, read_environ=False)
        assert params.load_local is False

        report = inspect_env_vars([_AppConfig], params=params)

        assert report.recognized == ("APP_PORT",)
        assert _names(report.unknown) == ["APP_TEST_ONLY"]
        assert report.sources == {"APP_PORT": ("dotenv",), "APP_TEST_ONLY": ("dotenv",)}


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

    def test_dotfile_scan_calls_read_env_files_without_interpolation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Dotfile scanning passes interpolate=False to read_env_files."""
        real_read_env_files = diagnostics_mod.read_env_files
        observed_interpolate: list[bool] = []

        def spy_read_env_files(*args: Any, **kwargs: Any) -> DotenvLayer:
            observed_interpolate.append(kwargs.get("interpolate", True))
            return real_read_env_files(*args, **kwargs)

        monkeypatch.setattr(diagnostics_mod, "read_env_files", spy_read_env_files)
        (tmp_path / ".env").write_text("APP_TOKEN=${SESSION_SECRET}\n")

        reports = find_unknown_env_vars([_AppConfig], env_dir=tmp_path, read_environ=False)

        assert _names(reports) == ["APP_TOKEN"]
        assert observed_interpolate == [False]

    def test_dotfile_scan_skips_read_env_files_when_layer_supplied_or_disabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """read_env_files is not invoked when dotenv_layer is supplied or read_dotfiles=False."""
        calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

        def fail_if_called(*args: Any, **kwargs: Any) -> DotenvLayer:
            calls.append((args, kwargs))
            raise AssertionError("read_env_files must not be called")

        monkeypatch.setattr(diagnostics_mod, "read_env_files", fail_if_called)

        layer = DotenvLayer(values={"APP_FROM_LAYER": "1"}, base_dir=tmp_path, files=())
        from_layer = find_unknown_env_vars([_AppConfig], dotenv_layer=layer, read_environ=False)
        from_env = find_unknown_env_vars(
            [_AppConfig], environ={"APP_FROM_ENV": "1"}, read_dotfiles=False
        )

        assert _names(from_layer) == ["APP_FROM_LAYER"]
        assert _names(from_env) == ["APP_FROM_ENV"]
        assert calls == []

    def test_scan_report_repr_and_fields_hold_no_source_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SESSION_SECRET", "hunter2")
        monkeypatch.setenv("APP_SECRET_LEFTOVER", "environment-hunter2")
        (tmp_path / ".env").write_text("APP_TOKEN=${SESSION_SECRET}\n")

        report = inspect_env_vars([_AppConfig], env_dir=tmp_path)

        assert [unknown.name for unknown in report.unknown] == [
            "APP_SECRET_LEFTOVER",
            "APP_TOKEN",
        ]
        # `sources` is part of the repr, so its name-only mapping is covered too.
        assert "sources=" in repr(report)
        assert "hunter2" not in repr(report)
        # The report keeps only the three name tuples and the per-name source
        # attribution: no dotfile layer, load parameters, schema, or config class.
        assert [field.name for field in dataclasses.fields(report)] == [
            "recognized",
            "ignored",
            "unknown",
            "sources",
        ]
        assert all(
            isinstance(getattr(report, field.name), tuple)
            for field in dataclasses.fields(report)
            if field.name != "sources"
        )
        assert isinstance(report.sources, Mapping)
        assert set(report.sources) == set(report.recognized) | set(report.ignored) | {
            unknown.name for unknown in report.unknown
        }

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

    def test_invalid_boolean_knob_value_never_reaches_logs(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("DOTENV_OVERRIDE", "hunter2!")

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            reports = find_unknown_env_vars([_AppConfig], read_dotfiles=False)

        assert reports == []
        assert "DOTENV_OVERRIDE" in caplog.text
        assert "hunter2!" not in caplog.text

    def test_invalid_selector_value_never_reaches_the_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class EnvSelected(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "APP_ENVIRONMENT"
            port: int = Field(default=8000)

        monkeypatch.setenv("APP_ENVIRONMENT", "hunter2!")

        with pytest.raises(ValueError, match="Invalid environment name") as exc_info:
            find_unknown_env_vars([EnvSelected], env_dir=tmp_path, read_environ=False)

        assert "hunter2!" not in str(exc_info.value)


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

    def test_scan_reports_case_mismatched_keys_a_strict_load_rejects(self, tmp_path: Path) -> None:
        class StrictConfig(DotEnvConfig):
            env_prefix = "APP_"
            extra_policy = "forbid"
            port: int = Field(default=8000)
            host: str = Field(default="localhost")

        (tmp_path / ".env").write_text("APP_PORT=9000\napp_port=9001\nApp_Host=db.internal\n")

        scan = find_unknown_env_vars([StrictConfig], env_dir=tmp_path, read_environ=False)
        assert _names(scan) == ["App_Host", "app_port"]

        with pytest.raises(MultipleValidationErrors) as exc_info:
            StrictConfig.load(env_dir=tmp_path, read_environ=False)

        assert [error.env_var_name for error in exc_info.value.errors] == [
            "App_Host",
            "app_port",
        ]


class TestWindowsEnvironSpellingParity:
    """Windows uppercases real ``os.environ`` keys, so the scan reads them as ``load()`` does."""

    def test_uppercased_ambient_key_is_not_reported_for_a_mixed_case_tree(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_HOST", "db.internal")

        reports = find_unknown_env_vars([_MixedCasePrefixConfig], read_dotfiles=False)

        assert reports == []

    def test_uppercased_ambient_alias_and_selector_are_recognized(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Declared-spelling parity covers absolute aliases and root selectors too."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            env_selector_var = "App_Environment"
            extra_policy = "forbid"
            api_key: str = Field(default="", alias="App_ServiceKey")

        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_ENVIRONMENT", "prod")
        monkeypatch.setenv("APP_SERVICEKEY", "secret")

        Config.load(read_dotfiles=False)
        reports = find_unknown_env_vars([Config], read_dotfiles=False)

        assert reports == []

    def test_inspect_report_restores_declared_spellings_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``inspect_env_vars()`` reads the ambient environment as ``load()`` does."""
        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_HOST", "db.internal")

        report = inspect_env_vars([_MixedCasePrefixConfig], read_dotfiles=False)

        assert report.recognized == ("App_HOST",)
        assert report.unknown == ()

    def test_inspect_report_recognizes_every_case_variant_alias_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One case-insensitive ambient key backs every alias spelling load can read."""

        class Config(DotEnvConfig):
            env_prefix = "APP_"
            api_key: str = Field(default="", alias=["App_ServiceKey", "APP_SERVICEKEY"])

        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_SERVICEKEY", "secret")

        report = inspect_env_vars([Config], read_dotfiles=False)

        assert report.recognized == ("APP_SERVICEKEY", "App_ServiceKey")
        assert report.unknown == ()

    def test_uppercased_dotfile_key_is_still_reported_when_the_env_holds_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The mapping applies to the real process environment only."""
        (tmp_path / ".env").write_text("APP_HOST=from-file\n")
        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_HOST", "db.internal")

        reports = find_unknown_env_vars([_MixedCasePrefixConfig], env_dir=tmp_path)

        assert [(report.name, report.sources) for report in reports] == [("APP_HOST", ("dotenv",))]

    def test_explicit_environ_mapping_stays_case_sensitive(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A caller-supplied mapping is not the process environment."""
        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_HOST", "db.internal")

        reports = find_unknown_env_vars(
            [_MixedCasePrefixConfig], environ={"APP_HOST": "x"}, read_dotfiles=False
        )

        assert [(report.name, report.sources) for report in reports] == [("APP_HOST", ("environ",))]

    def test_uppercased_ambient_key_is_reported_off_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """POSIX ``os.environ`` is case-sensitive, so the spelling is a real typo."""
        monkeypatch.setenv("APP_HOST", "db.internal")

        reports = find_unknown_env_vars([_MixedCasePrefixConfig], read_dotfiles=False)

        assert _names(reports) == ["APP_HOST"]

    def test_uppercase_tree_still_reports_an_ambient_typo(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A tree with no mixed-case spelling has nothing to map."""
        simulate_windows_environ(monkeypatch)
        monkeypatch.setenv("APP_TYPO", "1")

        reports = find_unknown_env_vars([_AppConfig], read_dotfiles=False)

        assert _names(reports) == ["APP_TYPO"]


# --- The assembled multi-config journey -------------------------------------
#
# Two sibling configs sharing one real `.env` cascade and the process
# environment, exercising every cross-slice surface together: nested
# sections, `Field(metadata=...)`, `SecretStr`, a percent-encoded DSN
# password, `Field(sensitive=True)` URL & mapping fields,
# `extra_ignored_prefixes`, and `extra_policy="forbid"`.

_APP_TOKEN = "assembled-token-hunter2"
_DB_URL = "postgresql://svc:p%40ssw0rd@db.internal:5432/app"
_OTLP_URL = "https://svc:p%40ss@otel.internal/v1/traces"

# `iter_sensitive_values()` on a loaded `_ServiceAppConfig`, in first-seen
# order: the DSN's raw and decoded passwords, the token, the sensitive URL
# plus its passwords, and the sensitive mapping's values (never key names).
_APP_SECRETS = (
    "p%40ssw0rd",
    "p@ssw0rd",
    _APP_TOKEN,
    _OTLP_URL,
    "p%40ss",
    "p@ss",
    "scrubber-only",
)

# Every `Field(metadata=...)` value declared on the journey's configs. These
# must never reach any display surface.
_METADATA_VALUES = ("data-team", "platform", "observability", "quarterly")


class _TelemetrySection(DotEnvConfig):
    """Nested credentials section with its own prefix and metadata."""

    env_prefix = "APP_TELEMETRY_"
    otlp_url: HttpUrl = Field(sensitive=True, metadata={"owner": "platform"})
    labels: dict[str, str] = Field(
        default_factory=dict, sensitive=True, metadata={"team": "observability"}
    )


class _ServiceAppConfig(DotEnvConfig):
    """The journey's app root: selector, strict extras, and secrets."""

    env_prefix = "APP_"
    env_selector_var = "APP_ENVIRONMENT"
    extra_policy = "forbid"
    extra_ignored_prefixes = frozenset({"APP_LEGACY_"})
    database_url: PostgresDsn = Field(metadata={"owner": "data-team"})
    api_token: SecretStr = Field(metadata={"rotation": "quarterly"})
    telemetry: _TelemetrySection = Field(default_factory=_TelemetrySection)


class _ServiceWorkerConfig(DotEnvConfig):
    """The journey's sibling worker, sharing the same cascade and selector."""

    env_prefix = "WORKER_"
    env_selector_var = "APP_ENVIRONMENT"
    extra_policy = "forbid"
    extra_ignored_vars = frozenset({"WORKER_LEGACY_FLAG"})
    queue_url: str = Field(default="redis://localhost:6379/0")
    concurrency: int = Field(default=4)
    api_base_url: str = Field(default="", alias="API_BASE_URL")


def _write_service_cascade(tmp_path: Path, *, extra_prod: str = "") -> None:
    """Write the journey's real `.env` / `.env.prod` cascade into *tmp_path*."""
    (tmp_path / ".env").write_text(
        "APP_ENVIRONMENT=prod\n"
        f"APP_DATABASE_URL={_DB_URL}\n"
        f"APP_API_TOKEN={_APP_TOKEN}\n"
        f"APP_TELEMETRY_OTLP_URL={_OTLP_URL}\n"
        "APP_TELEMETRY_LABELS=team=scrubber-only\n"
        "APP_LEGACY_TRACE=1\n"
        "WORKER_QUEUE_URL=redis://queue.internal:6379/0\n"
        "WORKER_LEGACY_FLAG=1\n"
        "API_BASE_URL=https://api.internal\n"
    )
    (tmp_path / ".env.prod").write_text(extra_prod)


class TestAssembledMultiConfigJourney:
    """Every new surface running together over real files and `os.environ`.

    The unit modules own the per-feature matrices; this journey proves the
    assembled system: that the introspection surface, secret extraction, the
    strict `extra_policy` load, and the multi-config pre-flight scan all agree
    about one real application, and that no secret or metadata reaches a
    display surface.
    """

    def test_loaded_configs_match_the_introspected_schema(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A real cascade load reads exactly the names the schema reports."""
        monkeypatch.setenv("APP_ENVIRONMENT", "prod")
        # The process environment beats the dotfile for this one field.
        monkeypatch.setenv("WORKER_CONCURRENCY", "8")
        _write_service_cascade(tmp_path)

        app = _ServiceAppConfig.load(env_dir=tmp_path)
        worker = _ServiceWorkerConfig.load(env_dir=tmp_path)

        assert app.database_url.parsed.password == "p%40ssw0rd"
        assert app.database_url.password == "p@ssw0rd"
        assert app.api_token.get_secret_value() == _APP_TOKEN
        assert str(app.telemetry.otlp_url) == _OTLP_URL
        assert app.telemetry.labels == {"team": "scrubber-only"}
        assert worker.queue_url == "redis://queue.internal:6379/0"
        assert worker.concurrency == 8
        assert worker.api_base_url == "https://api.internal"

        app_env_vars = _ServiceAppConfig.env_var_names()
        assert app_env_vars == {
            "APP_DATABASE_URL",
            "APP_API_TOKEN",
            "APP_TELEMETRY_OTLP_URL",
            "APP_TELEMETRY_LABELS",
        }
        # Parity between the two schema views: every declared name is reported,
        # and the selector is never reported as one of them.
        assert app_env_vars == {
            name for spec in _ServiceAppConfig.iter_fields() for name in spec.env_vars
        }
        assert "APP_ENVIRONMENT" not in app_env_vars
        assert _ServiceWorkerConfig.env_var_names() == {
            "API_BASE_URL",
            "WORKER_QUEUE_URL",
            "WORKER_CONCURRENCY",
        }

    def test_introspection_exposes_metadata_sensitivity_and_prefixes(self) -> None:
        """Specs carry metadata and sensitivity; exemptions stay out of prefixes."""
        app_specs: dict[str, FieldSpec] = {
            spec.dotted_name: spec for spec in _ServiceAppConfig.iter_fields()
        }

        assert app_specs["database_url"].metadata == {"owner": "data-team"}
        assert app_specs["api_token"].metadata == {"rotation": "quarterly"}
        assert app_specs["telemetry.otlp_url"].metadata == {"owner": "platform"}
        assert app_specs["telemetry.labels"].metadata == {"team": "observability"}

        # Sensitive by type, by flag, and by both.
        assert app_specs["database_url"].sensitive is True
        assert app_specs["api_token"].sensitive is True
        assert app_specs["telemetry.otlp_url"].sensitive is True
        assert app_specs["telemetry.labels"].sensitive is True

        # Every declared prefix joins the scope, including the nested one;
        # the `extra_ignored_prefixes` exemption never does.
        assert _ServiceAppConfig.env_prefixes() == {"APP_", "APP_TELEMETRY_"}
        assert _ServiceWorkerConfig.env_prefixes() == {"WORKER_"}

    def test_preflight_scan_agrees_with_strict_extra_policy_loads(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The scan reports exactly what each sibling's strict load rejects."""
        monkeypatch.setenv("APP_ENVIRONMENT", "prod")
        _write_service_cascade(tmp_path, extra_prod="APP_PROT=9090\nWORKER_QUEU=7\n")

        scan = find_unknown_env_vars([_ServiceAppConfig, _ServiceWorkerConfig], env_dir=tmp_path)

        # The typos are reported with their dotfile source; the allowlisted
        # `APP_LEGACY_TRACE` / `WORKER_LEGACY_FLAG`, the sibling fields, and
        # the root selector `APP_ENVIRONMENT` in the same layer are not.
        assert [(report.name, report.sources) for report in scan] == [
            ("APP_PROT", ("dotenv",)),
            ("WORKER_QUEU", ("dotenv",)),
        ]

        with pytest.raises(UnknownFieldError) as app_exc:
            _ServiceAppConfig.load(env_dir=tmp_path)
        with pytest.raises(UnknownFieldError) as worker_exc:
            _ServiceWorkerConfig.load(env_dir=tmp_path)

        assert app_exc.value.env_var_name == "APP_PROT"
        assert worker_exc.value.env_var_name == "WORKER_QUEU"

    def test_inspect_report_partitions_the_assembled_namespace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The full report and the unknown projection agree on one real cascade."""
        monkeypatch.setenv("APP_ENVIRONMENT", "prod")
        monkeypatch.setenv("WORKER_CONCURRENCY", "8")
        _write_service_cascade(
            tmp_path,
            extra_prod=(
                "APP_DATABASE_UR=postgres://typo\napp_api_token=case-mismatched\nWORKER_QUEU=7\n"
            ),
        )

        report = inspect_env_vars([_ServiceAppConfig, _ServiceWorkerConfig], env_dir=tmp_path)
        unknowns = find_unknown_env_vars(
            [_ServiceAppConfig, _ServiceWorkerConfig], env_dir=tmp_path
        )

        assert set(report.recognized) == {
            "API_BASE_URL",
            "APP_API_TOKEN",
            "APP_DATABASE_URL",
            "APP_ENVIRONMENT",
            "APP_TELEMETRY_LABELS",
            "APP_TELEMETRY_OTLP_URL",
            "WORKER_CONCURRENCY",
            "WORKER_QUEUE_URL",
        }
        assert set(report.ignored) == {"APP_LEGACY_TRACE", "WORKER_LEGACY_FLAG"}
        assert [(unknown.name, unknown.sources) for unknown in report.unknown] == [
            ("APP_DATABASE_UR", ("dotenv",)),
            ("WORKER_QUEU", ("dotenv",)),
            ("app_api_token", ("dotenv",)),
        ]
        assert list(report.unknown) == unknowns

        # A prefix-stripped typo and a case-mismatched spelling both find their
        # declared name; nothing near a sibling namespace leaks in.
        by_name = {unknown.name: unknown for unknown in report.unknown}
        database_suggestions = by_name["APP_DATABASE_UR"].suggestions
        assert database_suggestions[0] == "APP_DATABASE_URL"
        assert "WORKER_QUEUE_URL" not in database_suggestions
        assert by_name["app_api_token"].suggestions == ("APP_API_TOKEN",)

        # The buckets are sorted, unique, and pairwise disjoint.
        assert report.recognized == tuple(sorted(set(report.recognized)))
        assert report.ignored == tuple(sorted(set(report.ignored)))
        bucket_names = [
            set(report.recognized),
            set(report.ignored),
            {unknown.name for unknown in report.unknown},
        ]
        assert len(set().union(*bucket_names)) == sum(len(bucket) for bucket in bucket_names)

    def test_ignored_suggestions_are_opt_in_across_the_assembled_scan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An exact-ignored name is suggested only when the caller opts in."""
        monkeypatch.setenv("APP_ENVIRONMENT", "prod")
        _write_service_cascade(tmp_path, extra_prod="WORKER_LEGACY_FLAQ=1\n")

        default = inspect_env_vars([_ServiceAppConfig, _ServiceWorkerConfig], env_dir=tmp_path)
        opted_in = inspect_env_vars(
            [_ServiceAppConfig, _ServiceWorkerConfig],
            env_dir=tmp_path,
            include_ignored_in_suggestions=True,
        )

        assert [unknown.name for unknown in default.unknown] == ["WORKER_LEGACY_FLAQ"]
        assert [unknown.name for unknown in opted_in.unknown] == ["WORKER_LEGACY_FLAQ"]
        assert default.unknown[0].suggestions == ()
        assert opted_in.unknown[0].suggestions == ("WORKER_LEGACY_FLAG",)

    def test_warn_load_and_scan_report_the_same_typo(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A warning-level strict policy and the pre-flight scan agree on the key."""

        class WarnApp(_ServiceAppConfig):
            extra_policy = "warn"

        monkeypatch.setenv("APP_ENVIRONMENT", "prod")
        _write_service_cascade(tmp_path, extra_prod="APP_PROT=9090\nWORKER_QUEU=7\n")

        with caplog.at_level(logging.WARNING, logger="dotenvmodel"):
            loaded = WarnApp.load(env_dir=tmp_path)

        assert loaded.database_url.parsed.password == "p%40ssw0rd"
        assert "APP_PROT" in caplog.text
        # The sibling's key is outside this load's APP_ scope, so only the
        # joint scan reports it.
        assert "WORKER_QUEU" not in caplog.text

        report = inspect_env_vars([_ServiceAppConfig, _ServiceWorkerConfig], env_dir=tmp_path)
        assert [unknown.name for unknown in report.unknown] == ["APP_PROT", "WORKER_QUEU"]

    def test_preflight_scan_suggests_only_declared_names_and_selectors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Suggestions come from declared env vars and the root selector only."""
        monkeypatch.setenv("APP_ENVIRONMENT", "prod")
        _write_service_cascade(
            tmp_path,
            extra_prod="APP_PROT=1\nAPP_ENVIRONMNT=prod\nWORKER_QUEU=1\n",
        )

        scan = find_unknown_env_vars([_ServiceAppConfig, _ServiceWorkerConfig], env_dir=tmp_path)

        declared = (
            _ServiceAppConfig.env_var_names()
            | _ServiceWorkerConfig.env_var_names()
            | {"APP_ENVIRONMENT"}
        )
        suggestions = {suggestion for report in scan for suggestion in report.suggestions}

        assert suggestions  # the typos above are close enough to suggest
        assert suggestions <= declared
        by_name = {report.name: report for report in scan}
        assert by_name["APP_ENVIRONMNT"].suggestions[0] == "APP_ENVIRONMENT"

    def test_no_secret_or_metadata_reaches_any_display_surface(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Loaded plaintext secrets and metadata values never appear on display."""
        monkeypatch.setenv("APP_ENVIRONMENT", "prod")
        _write_service_cascade(tmp_path)
        app = _ServiceAppConfig.load(env_dir=tmp_path)
        worker = _ServiceWorkerConfig.load(env_dir=tmp_path)

        secrets = set(app.iter_sensitive_values()) | set(worker.iter_sensitive_values())
        assert secrets == set(_APP_SECRETS)

        specs = (*_ServiceAppConfig.iter_fields(), *_ServiceWorkerConfig.iter_fields())
        surfaces = {
            "describe table": app.describe("table"),
            "describe markdown": app.describe("markdown"),
            "describe json": app.describe("json"),
            "describe html": app.describe("html"),
            "describe dotenv": app.describe("dotenv"),
            "app env example": app.generate_env_example(),
            "worker describe": worker.describe(),
            "worker env example": worker.generate_env_example(),
            **{f"repr({spec.dotted_name})": repr(spec) for spec in specs},
            **{f"repr(field_info {spec.dotted_name})": repr(spec.field_info) for spec in specs},
        }

        for surface_name, text in surfaces.items():
            for secret in secrets:
                assert secret not in text, f"{surface_name} leaked a secret"
            for metadata_value in _METADATA_VALUES:
                assert metadata_value not in text, f"{surface_name} leaked metadata"

    def test_unknown_field_error_is_values_free(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A rejected unknown key reports its name, never the value it held."""
        monkeypatch.setenv("APP_ENVIRONMENT", "prod")
        _write_service_cascade(tmp_path, extra_prod=f"APP_PROT={_APP_TOKEN}\n")

        with pytest.raises(UnknownFieldError) as exc_info:
            _ServiceAppConfig.load(env_dir=tmp_path)

        assert exc_info.value.env_var_name == "APP_PROT"
        assert exc_info.value.value is None
        assert _APP_TOKEN not in str(exc_info.value)

    def test_scan_never_expands_or_exposes_a_referenced_secret(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A `${SECRET}` reference is reported by name, never resolved."""
        monkeypatch.setenv("APP_ENVIRONMENT", "prod")
        monkeypatch.setenv("SESSION_SECRET", "referenced-hunter2")
        _write_service_cascade(tmp_path, extra_prod="APP_TOKEN_REF=${SESSION_SECRET}\n")

        reports = find_unknown_env_vars([_ServiceAppConfig, _ServiceWorkerConfig], env_dir=tmp_path)

        assert _names(reports) == ["APP_TOKEN_REF"]
        assert "referenced-hunter2" not in repr(reports)
        assert all("referenced-hunter2" not in report.name for report in reports)


class TestOptionalNestedAliasesAndSecrets:
    """The diagnostics and secret-extraction surfaces treat a fallback alias
    of an optional section's leaf exactly like the leaf's primary name."""

    def test_scan_recognizes_fallback_aliases_of_optional_section_leaves(self) -> None:
        class Service(DotEnvConfig):
            env_prefix = "APP_SERVICE_"
            tier: str = Field(
                default="dev",
                alias=["APP_SERVICE_NEW_TIER", "APP_SERVICE_OLD_TIER"],
                choices=["Dev", "Prod"],
                case_sensitive=False,
            )

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            service: Service | None = Field(default=None)

        scan = find_unknown_env_vars(
            [Root],
            environ={"APP_SERVICE_OLD_TIER": "prod", "APP_SERVICE_TIRE": "prod"},
            read_dotfiles=False,
        )

        assert _names(scan) == ["APP_SERVICE_TIRE"]

    def test_secret_delivered_through_a_fallback_alias_is_extracted(self) -> None:
        class Service(DotEnvConfig):
            env_prefix = "APP_SERVICE_"
            token: SecretStr = Field(
                default=SecretStr("unset"),
                alias=["APP_SERVICE_NEW_TOKEN", "APP_SERVICE_OLD_TOKEN"],
            )

        class Root(DotEnvConfig):
            env_prefix = "APP_"
            service: Service | None = Field(default=None)

        inactive = Root.load_from_dict({})
        assert list(inactive.iter_sensitive_values()) == []

        active = Root.load_from_dict({"APP_SERVICE_OLD_TOKEN": "fallback-s3cret"})
        assert list(active.iter_sensitive_values()) == ["fallback-s3cret"]


class TestNonBoolLoadKnobs:
    """Diagnostics reject non-bool load knobs before any schema walk or file I/O."""

    @staticmethod
    def _scan(scan_name: str, configs: list[type[DotEnvConfig]], **kwargs: Any) -> object:
        scan = inspect_env_vars if scan_name == "inspect_env_vars" else find_unknown_env_vars
        return scan(configs, **kwargs)

    @pytest.mark.parametrize("scan_name", ["inspect_env_vars", "find_unknown_env_vars"])
    @pytest.mark.parametrize("configs", [[], [_AppConfig]], ids=["empty", "configured"])
    @pytest.mark.parametrize(
        "option_name", ["override", "read_dotfiles", "read_environ", "load_local"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_rejects_non_bool_load_knobs_before_io(
        self,
        tmp_path: Path,
        scan_name: str,
        configs: list[type[DotEnvConfig]],
        option_name: str,
        invalid: Any,
    ) -> None:
        kwargs: dict[str, Any] = {option_name: invalid, "env_dir": tmp_path / "missing"}

        with pytest.raises(TypeError) as exc_info:
            self._scan(scan_name, configs, **kwargs)

        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize("scan_name", ["inspect_env_vars", "find_unknown_env_vars"])
    @pytest.mark.parametrize(
        "option_name", ["override", "read_dotfiles", "read_environ", "load_local"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_rejects_non_bool_explicit_knobs_alongside_a_params_record(
        self, tmp_path: Path, scan_name: str, option_name: str, invalid: Any
    ) -> None:
        kwargs: dict[str, Any] = {option_name: invalid}

        with pytest.raises(TypeError) as exc_info:
            self._scan(scan_name, [_AppConfig], params=_load_params(tmp_path), **kwargs)

        message = str(exc_info.value)
        assert option_name in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    @pytest.mark.parametrize("scan_name", ["inspect_env_vars", "find_unknown_env_vars"])
    @pytest.mark.parametrize("configs", [[], [_AppConfig]], ids=["empty", "configured"])
    @pytest.mark.parametrize(
        "field_name", ["override", "read_dotfiles", "read_environ", "load_local"]
    )
    @pytest.mark.parametrize("invalid", ["false", ["hunter2"]], ids=["str", "list"])
    def test_hand_built_load_params_non_bool_fields_are_rejected(
        self,
        tmp_path: Path,
        scan_name: str,
        configs: list[type[DotEnvConfig]],
        field_name: str,
        invalid: Any,
    ) -> None:
        params = dataclasses.replace(_load_params(tmp_path), **{field_name: invalid})

        with pytest.raises(TypeError) as exc_info:
            self._scan(scan_name, configs, params=params)

        message = str(exc_info.value)
        assert f"params.{field_name}" in message
        assert type(invalid).__name__ in message
        assert_secret_absent_from_chain(exc_info.value, "hunter2")

    def test_rejects_non_bool_read_dotfiles_before_dotenv_layer_promotion(
        self, tmp_path: Path
    ) -> None:
        layer = DotenvLayer(values={"APP_PORT": "1"}, base_dir=tmp_path, files=())
        invalid: Any = "false"

        with pytest.raises(TypeError, match="read_dotfiles must be a bool or None"):
            inspect_env_vars([_AppConfig], dotenv_layer=layer, read_dotfiles=invalid)

    def test_rejects_non_bool_read_environ_before_environ_promotion(self) -> None:
        invalid: Any = "false"

        with pytest.raises(TypeError, match="read_environ must be a bool or None"):
            inspect_env_vars(
                [_AppConfig],
                read_dotfiles=False,
                environ={},
                read_environ=invalid,
            )
