"""Strict type-checking fixture for the public surface of an installed dotenvmodel.

Pytest does not collect this module — its collection glob is ``test_*.py`` —
because it is not a test: the external ``pyright`` and ``ty`` checks compile it
against a freshly built wheel, so they see the package exactly as an installed
strict-mode consumer does. A construct that needs a suppression here is a
defect in the typing surface, not in this file.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Literal

import dotenvmodel
import dotenvmodel.config
from dotenvmodel import (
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
    SecretStr,
    UnknownEnvVar,
    describe_configs,
    find_unknown_env_vars,
    generate_env_example,
    get_env_var_name,
    inspect_env_vars,
    read_env_file,
    resolve_load_params,
)
from dotenvmodel.testing import DOTENV_KNOB_VARS, isolated_env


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


def knob_names() -> frozenset[str]:
    """The knob set re-exported through `dotenvmodel.testing`."""
    return DOTENV_KNOB_VARS


def load_from_read_only_mapping(values: dict[str, str]) -> Settings:
    """A read-only `MappingProxyType` view is accepted and never mutated."""
    return Settings.load_from_dict(MappingProxyType(values))


def load_from_any_mapping(values: Mapping[str, str]) -> Settings:
    """Any `Mapping`, not just a `dict`, is accepted by name."""
    return Settings.load_from_dict(values)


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


def loaded_values(config: Settings) -> tuple[str, str, dict[str, bool], str]:
    """Typed reads of the values a loaded config exposes."""
    return (
        config.api_key.get_secret_value(),
        str(config.base_url),
        config.feature_flags,
        dotenvmodel.__version__,
    )
