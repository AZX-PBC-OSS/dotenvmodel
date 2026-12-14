"""Strict type-checking fixture for the public surface of an installed dotenvmodel.

Pytest does not collect this module — its collection glob is ``test_*.py`` —
because it is not a test: the external ``pyright`` and ``ty`` checks compile it
against a freshly built wheel, so they see the package exactly as an installed
strict-mode consumer does. A construct that needs a suppression here is a
defect in the typing surface, not in this file.
"""

from collections.abc import Iterator, Mapping, Sequence
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar, Literal, assert_type

import dotenvmodel
import dotenvmodel.config
from dotenvmodel import (
    BaseDsn,
    DotEnvConfig,
    DotenvLayer,
    EnvScanReport,
    Field,
    FieldDescription,
    FieldInfo,
    FieldSource,
    HttpUrl,
    Json,
    LoadParams,
    PostgresDsn,
    RedisDsn,
    SecretStr,
    UnknownEnvVar,
    UnknownFieldError,
    ValidationError,
    describe_configs,
    find_unknown_env_vars,
    generate_env_example,
    get_env_var_name,
    inspect_env_vars,
    read_env_file,
    resolve_load_params,
)
from dotenvmodel.diagnostics import EnvVarSource
from dotenvmodel.testing import DOTENV_KNOB_VARS, isolated_env

type WorkerCount = int | Literal["auto"]


class Vault(DotEnvConfig):
    """A credential section a consumer mounts with ``Field(sensitive=True)``."""

    env_prefix = "CONSUMER_VAULT_"
    token: str = Field(min_length=8)
    role: Literal["reader", "writer"] = Field(default="reader")


type VaultAlias = Vault


class VaultedSettings(DotEnvConfig):
    """One section class mounted plainly, optionally, and through a PEP 695 alias."""

    env_prefix = "CONSUMER_VAULTED_"
    creds: Vault = Field(default_factory=Vault, sensitive=True)
    maybe_creds: Vault | None = Field(default=None, sensitive=True)
    aliased_creds: VaultAlias = Field(default_factory=Vault, sensitive=True)


class Database(DotEnvConfig):
    """A nested section with its own prefix."""

    env_prefix = "CONSUMER_DB_"
    host: str = Field(default="localhost")
    port: int = Field(default=5432, ge=1, le=65535)


class Settings(DotEnvConfig):
    """A root config using the documented field options and value types."""

    env_prefix = "CONSUMER_"
    mode: Literal["dev", "prod"] = Field(default="dev", choices=("dev", "prod"))
    api_key: SecretStr = Field(sensitive=True)
    base_url: HttpUrl = Field(default="https://example.test")
    feature_flags: Json[dict[str, bool]] = Field(default="{}")
    database: Database = Field(default_factory=Database)


class UnionSettings(DotEnvConfig):
    """Disjoint ``Literal | Scalar`` unions keep their precise public types."""

    env_prefix = "UNION_"
    workers: WorkerCount = Field(default="auto", ge=1)
    timeout: timedelta | Literal["never"] | None = Field(default=None)


def load_union_settings() -> UnionSettings:
    """An aliased disjoint union declaration loads through the public entry point."""
    return UnionSettings.load(read_dotfiles=False)


def union_field_values(
    config: UnionSettings,
) -> tuple[int | Literal["auto"], timedelta | Literal["never"] | None]:
    """Typed reads keep the declared union spelling on both arms."""
    assert_type(config.workers, int | Literal["auto"])
    assert_type(config.timeout, timedelta | Literal["never"] | None)
    return config.workers, config.timeout


def resolved_worker_count(config: UnionSettings) -> int:
    """A consumer narrows the bounded union before doing arithmetic."""
    workers = config.workers
    if isinstance(workers, int):
        return workers + 1
    assert_type(workers, Literal["auto"])
    return 4


def resolved_timeout_seconds(config: UnionSettings) -> float:
    """A consumer narrows an optional union before calling its methods."""
    timeout = config.timeout
    if timeout is None:
        return 0.0
    if isinstance(timeout, timedelta):
        return timeout.total_seconds()
    assert_type(timeout, Literal["never"])
    return -1.0


class RuntimePaths(DotEnvConfig):
    """A root config whose `Path` options and load parameters a consumer reads."""

    env_prefix = "RUNTIME_"
    cache_dir: Path = Field(default=Path("cache"), resolve_relative_to="env_dir")
    certificates: list[Path] = Field(default_factory=list, require_file=True)
    upload_root: Path | None = Field(default=None, require_dir=True)
    raw_path: Path = Field(default=Path("raw"), resolve_path=False)

    def post_load(self) -> list[ValidationError] | None:
        """The running load's parameters are available inside the hook."""
        params = self.loaded_with()
        if params.env == "prod" and self.upload_root is None:
            return [
                ValidationError(
                    field_name="upload_root",
                    value=None,
                    error_msg="upload_root must be set in prod",
                )
            ]
        return None


def load_runtime_paths() -> RuntimePaths:
    """Every documented `Path` option is accepted by the declaration surface."""
    return RuntimePaths.load(read_dotfiles=False)


class CollectionSettings(DotEnvConfig):
    """Delimited collection options a strict consumer declares and reads."""

    env_prefix = "COLLECTION_"
    hosts: list[str] = Field(default_factory=list, drop_empty=True)
    ports: set[int] = Field(default_factory=set, drop_empty=True)
    coordinates: tuple[str, ...] = Field(default=(), drop_empty=True)


def load_collections() -> CollectionSettings:
    """The `drop_empty` option is accepted by the declaration surface."""
    return CollectionSettings.load(read_dotfiles=False)


def collection_values(
    config: CollectionSettings,
) -> tuple[list[str], set[int], tuple[str, ...]]:
    """Typed reads keep the declared collection spelling."""
    assert_type(config.hosts, list[str])
    assert_type(config.ports, set[int])
    assert_type(config.coordinates, tuple[str, ...])
    return config.hosts, config.ports, config.coordinates


class BlankRejectingSettings(DotEnvConfig):
    """Exact-string blank rejection a strict consumer declares and reads."""

    env_prefix = "NOBLANK_"
    secret_token: SecretStr = Field(min_length=16, strip=False, reject_blank=True)
    region: str = Field(min_length=16, strip=False, reject_blank=True)
    optional_secret: SecretStr | None = Field(
        default=None, min_length=16, strip=False, reject_blank=True
    )
    optional_region: str | None = Field(default=None, min_length=16, strip=False, reject_blank=True)


def load_blank_rejecting_settings() -> BlankRejectingSettings:
    """The `reject_blank` option is accepted by the declaration surface."""
    return BlankRejectingSettings.load(read_dotfiles=False)


def blank_rejecting_values(
    config: BlankRejectingSettings,
) -> tuple[SecretStr, str, SecretStr | None, str | None]:
    """Typed reads keep the declared string and optional spellings."""
    assert_type(config.secret_token, SecretStr)
    assert_type(config.region, str)
    assert_type(config.optional_secret, SecretStr | None)
    assert_type(config.optional_region, str | None)
    return config.secret_token, config.region, config.optional_secret, config.optional_region


def runtime_path_values(config: RuntimePaths) -> tuple[Path, list[Path], Path | None, Path]:
    """Typed reads of the values a `Path` field with options exposes."""
    assert_type(config.cache_dir, Path)
    assert_type(config.upload_root, Path | None)
    return config.cache_dir, config.certificates, config.upload_root, config.raw_path


def load_parameters_seen_by_post_load(config: RuntimePaths) -> tuple[str, Path, bool]:
    """`loaded_with()` returns the typed record of the load that ran the hook."""
    params: LoadParams = config.loaded_with()
    return params.env, params.env_dir, params.read_dotfiles


class NumericStepSettings(DotEnvConfig):
    """Exact numeric divisibility declarations a strict consumer writes."""

    env_prefix = "STEP_"
    batch_size: int = Field(default=100, multiple_of=100)
    ratio: Decimal = Field(default=Decimal("0.25"), multiple_of=Decimal("0.01"))
    timeout: float | None = Field(default=None, multiple_of=0.5)
    workers: WorkerCount = Field(default="auto", multiple_of=2)


def load_numeric_steps() -> NumericStepSettings:
    """The `multiple_of` option is accepted by the declaration surface."""
    return NumericStepSettings.load(read_dotfiles=False)


def numeric_step_values(config: NumericStepSettings) -> tuple[int, Decimal, float | None]:
    """Typed reads keep the declared numeric spelling on every field."""
    assert_type(config.batch_size, int)
    assert_type(config.ratio, Decimal)
    assert_type(config.timeout, float | None)
    return config.batch_size, config.ratio, config.timeout


class TtlSettings(DotEnvConfig):
    """A class-level cache TTL, declared as class state rather than a field."""

    env_prefix = "TTL_"
    cached_ttl: ClassVar[timedelta | float | None] = timedelta(minutes=5)
    mode: str = Field(default="dev")


class ForeverCachedSettings(TtlSettings):
    """A subclass may switch expiry off without redeclaring any field."""

    cached_ttl: ClassVar[timedelta | float | None] = None


class UnannotatedTtlSettings(DotEnvConfig):
    """A config overriding `cached_ttl` without an explicit `ClassVar` annotation."""

    env_prefix = "UNANNOTATED_TTL_"
    cached_ttl = 30.0
    mode: str = Field(default="dev")


def load_ttl_settings() -> tuple[TtlSettings, UnannotatedTtlSettings, timedelta | float | None]:
    """The TTL is readable class state and `cached()` keeps the concrete class."""
    cached = TtlSettings.cached(read_dotfiles=False)
    unannotated = UnannotatedTtlSettings.cached(read_dotfiles=False)
    assert_type(cached, TtlSettings)
    assert_type(unannotated, UnannotatedTtlSettings)
    assert_type(TtlSettings.cached_ttl, timedelta | float | None)
    assert_type(UnannotatedTtlSettings.cached_ttl, timedelta | float | None)
    return cached, unannotated, ForeverCachedSettings.cached_ttl


class GrpcDsn(BaseDsn):
    """A custom DSN with unannotated class knobs."""

    allowed_schemes = ("grpc", "grpcs")
    require_host = True
    default_port = 443


class AnnotatedGrpcDsn(BaseDsn):
    """A custom DSN repeating the exact ClassVar annotation on every knob."""

    allowed_schemes: ClassVar[tuple[str, ...]] = ("grpc",)
    require_host: ClassVar[bool] = True
    default_port: ClassVar[int | None] = 443


class PinnedPostgresDsn(PostgresDsn):
    """A PostgreSQL DSN pinned to one driver, with the default port unset."""

    allowed_schemes: ClassVar[tuple[str, ...]] = ("postgresql+asyncpg",)
    default_port: ClassVar[int | None] = None
    allow_driver: ClassVar[bool] = False


class UnannotatedPostgresDsn(PostgresDsn):
    """A PostgreSQL DSN overriding the knobs without annotations."""

    allow_driver = False
    default_port = None


def knob_names() -> frozenset[str]:
    """The knob set re-exported through `dotenvmodel.testing`."""
    return DOTENV_KNOB_VARS


def load_from_read_only_mapping(values: dict[str, str]) -> Settings:
    """A read-only `MappingProxyType` view is accepted and never mutated."""
    return Settings.load_from_dict(MappingProxyType(values))


def load_from_any_mapping(values: Mapping[str, str]) -> Settings:
    """Any `Mapping`, not just a `dict`, is accepted by name."""
    return Settings.load_from_dict(values)


def single_field_from_mapping(values: Mapping[str, str]) -> tuple[str, FieldSource]:
    """One hermetic single-field lookup against a caller-supplied mapping."""
    value, source = Settings.load_field_with_source("mode", environ=values, read_dotfiles=False)
    return str(value), source


def single_field_from_read_only_mapping() -> str:
    """A read-only `MappingProxyType` supplies the environment for one lookup."""
    environ = MappingProxyType({"CONSUMER_MODE": "prod"})
    return str(Settings.load_field("mode", environ=environ, read_dotfiles=False))


def load_with_dotfiles_from_cwd() -> Settings:
    """The helper's directory and absent-knob arguments, as documented."""
    with isolated_env(Settings, read_dotfiles=True, load_local=None, env_dir=Path(".")):
        return Settings.load()


def describe_sections(sections: Sequence[type[Database]]) -> str:
    """A covariant `Sequence`, a literal list, and a tuple are all accepted."""
    covariant = describe_configs(sections)
    literal_list = describe_configs([Database])
    literal_tuple = describe_configs((Database,), output_format="markdown")
    return covariant + literal_list + literal_tuple


def env_template() -> str:
    return generate_env_example((Settings, Database))


def primary_env_var() -> str:
    return get_env_var_name("mode", prefix=Settings.env_prefix)


def resolved_parameters() -> LoadParams:
    return resolve_load_params(env="prod", read_dotfiles=False, load_local=True)


def dotfile_layer(path: Path) -> DotenvLayer:
    return read_env_file(path, missing_ok=True)


def field_metadata() -> FieldInfo:
    return Settings.get_fields()["mode"][1]


def described_rows() -> tuple[list[FieldDescription], tuple[str, ...]]:
    """Structured rows from `describe_fields()` and their typed alias tuple."""
    rows = Settings.describe_fields(recursive=True, truncate=False)
    aliases = rows[0].env_vars if rows else ()
    return rows, aliases


def winning_env_vars(config: Settings) -> Mapping[str, str | None]:
    """Read-only per-leaf provenance naming the winning env var."""
    return config.field_env_vars


def winning_source(
    config: Settings, field_name: str
) -> tuple[FieldSource, dotenvmodel.config.FieldSource]:
    """A leaf's provenance, typed through both public spellings of `FieldSource`."""
    exported: FieldSource = config.field_sources[field_name]
    qualified: dotenvmodel.config.FieldSource = config.field_sources[field_name]
    return exported, qualified


def scan_env_report(
    configs: Sequence[type[DotEnvConfig]],
    values: Mapping[str, str],
) -> tuple[
    EnvScanReport,
    tuple[str, ...],
    tuple[str, ...],
    tuple[UnknownEnvVar, ...],
    list[UnknownEnvVar],
]:
    """Covariant inputs and typed buckets on `inspect_env_vars()` / `EnvScanReport`."""
    report = inspect_env_vars(
        configs,
        read_dotfiles=False,
        environ=values,
        include_ignored_in_suggestions=True,
    )
    unknowns = find_unknown_env_vars(
        [Settings, Database],
        read_dotfiles=False,
        environ=MappingProxyType(dict(values)),
        include_ignored_in_suggestions=True,
    )
    return report, report.recognized, report.ignored, report.unknown, unknowns


def scan_env_report_sources(
    report: EnvScanReport,
) -> tuple[Mapping[str, tuple[EnvVarSource, ...]], tuple[EnvVarSource, ...]]:
    """Read-only per-variable source attribution on the scan report."""
    per_var_sources: Mapping[str, tuple[EnvVarSource, ...]] = report.sources
    return per_var_sources, per_var_sources["ANY_KEY"]


def scan_env_report_with_record(
    params: LoadParams,
    values: Mapping[str, str],
) -> tuple[EnvScanReport, list[UnknownEnvVar]]:
    """A resolved record fills both scan surfaces, alongside explicit overrides."""
    report = inspect_env_vars([Settings], params=params, environ=values)
    unknowns = find_unknown_env_vars(
        [Settings, Database],
        params=params,
        environ=MappingProxyType(dict(values)),
        include_suggestions=False,
    )
    return report, unknowns


def loaded_values(config: Settings) -> tuple[str, str, dict[str, bool], str]:
    """Typed reads of the values a loaded config exposes."""
    return (
        config.api_key.get_secret_value(),
        str(config.base_url),
        config.feature_flags,
        dotenvmodel.__version__,
    )


def secret_blankness(config: Settings) -> tuple[bool, bool]:
    """Typed reads of SecretStr truthiness and blankness."""
    assert_type(config.api_key.is_blank(), bool)
    return bool(config.api_key), config.api_key.is_blank()


def load_vaulted_settings() -> VaultedSettings:
    """Sensitive nested sections are accepted by the declaration surface."""
    return VaultedSettings.load(read_dotfiles=False)


def vault_values(config: VaultedSettings) -> tuple[str, Literal["reader", "writer"], Vault | None]:
    """Typed reads keep the section's declared leaf types under every mount."""
    assert_type(config.creds.token, str)
    assert_type(config.creds.role, Literal["reader", "writer"])
    assert_type(config.maybe_creds, Vault | None)
    assert_type(config.aliased_creds.token, str)
    return config.creds.token, config.creds.role, config.maybe_creds


def vault_scrubber_seed(config: VaultedSettings) -> Iterator[str]:
    """The scrubber seed reaches a sensitive section's secrets."""
    return config.iter_sensitive_values()


def vault_field_lookup(environ: Mapping[str, str]) -> str:
    """A sensitive-section leaf resolves through the single-field entry point."""
    value = VaultedSettings.load_field("creds.token", environ=environ, read_dotfiles=False)
    return str(value)


def class_knob_types() -> None:
    """Every DSN knob keeps its exact declared type on built-ins and subclasses."""
    assert_type(BaseDsn.allowed_schemes, tuple[str, ...])
    assert_type(BaseDsn.require_host, bool)
    assert_type(BaseDsn.default_port, int | None)
    assert_type(HttpUrl.allowed_schemes, tuple[str, ...])
    assert_type(PostgresDsn.default_port, int | None)
    assert_type(PostgresDsn.allow_driver, bool)
    assert_type(RedisDsn.allowed_schemes, tuple[str, ...])
    assert_type(RedisDsn.default_port, int | None)
    assert_type(GrpcDsn.default_port, int | None)
    assert_type(AnnotatedGrpcDsn.default_port, int | None)
    assert_type(PinnedPostgresDsn.allow_driver, bool)
    assert_type(PinnedPostgresDsn.default_port, int | None)
    assert_type(UnannotatedPostgresDsn.allow_driver, bool)


def pinned_postgres_components() -> tuple[str | None, str | None, str, str, str, str]:
    """Typed reads of the decoded DSN components a strict consumer uses."""
    dsn = PinnedPostgresDsn("postgresql+asyncpg://user%40team@host/db%20name#primary")
    assert_type(dsn.params, str)
    assert_type(dsn.parsed.params, str)
    return dsn.username, dsn.driver, dsn.database, dsn.fragment, dsn.parsed.params, dsn.params


def http_url_components(url: HttpUrl) -> tuple[str, str]:
    """`params` is `str` on `HttpUrl`, matching the raw parsed view."""
    assert_type(url.params, str)
    assert_type(url.parsed.params, str)
    return url.params, url.parsed.params


def custom_base_components(dsn: AnnotatedGrpcDsn) -> tuple[str | None, str, str]:
    """A custom DSN subclass exposes the inherited decoded component properties."""
    assert_type(dsn.port, int | None)
    assert_type(dsn.params, str)
    assert_type(dsn.parsed.params, str)
    return dsn.username, dsn.fragment, dsn.params


def scrubber_secrets(config: Settings, include_dsn_credentials: bool) -> Iterator[str]:
    """The scrubber seed honours the documented DSN credential flag."""
    if include_dsn_credentials:
        return config.iter_sensitive_values()
    return config.iter_sensitive_values(include_dsn_credentials=False)


def unknown_field_error(suggestions: Sequence[str]) -> UnknownFieldError:
    """An unknown-key error accepts suggested spellings and exposes them as a tuple."""
    error = UnknownFieldError("CONSUMER_PROT", suggestions=suggestions)
    assert_type(error.suggestions, tuple[str, ...])
    return error
