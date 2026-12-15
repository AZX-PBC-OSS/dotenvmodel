"""Type-safe environment configuration with automatic .env file loading.

dotenvmodel combines Pydantic-style field definitions with intelligent .env
file cascading inspired by Node.js dotenv patterns.

Quick Start:
    ```python
    from dotenvmodel import DotEnvConfig, Field

    class AppConfig(DotEnvConfig):
        database_url: str = Field()
        port: int = Field(default=8000, ge=1, le=65535)
        debug: bool = Field(default=False)

    config = AppConfig.load(env="dev")
    print(config.port)  # 8000
    ```

Public API:
    - `DotEnvConfig`: Base class for type-safe configuration
    - `Field`: Define fields with defaults, validation, and aliases
    - `Required`: Sentinel for required fields (alternative to `Field()`)
    - `ValidatorContext`: Context passed to `Field(validator=...)` hooks
    - `field_validator`: Decorator attaching custom validation/transformation
      hooks to fields by name, before or after type coercion
    - `DotEnvConfig.post_load`: Model-level hook for cross-field validation
      and normalization after loading
    - `DotEnvConfig.cached` / `DotEnvConfig.reset_cached` / `DotEnvConfig.cached_override`:
      Process-wide thread-safe singleton accessor, its reset, and a scoped
      self-restoring override for test isolation
    - `DotEnvConfig.is_cached` / `DotEnvConfig.peek_cached`: Read-only cache
      probes that never trigger `load()`
    - `DotEnvConfig.is_loaded` / `DotEnvConfig.field_sources` /
      `DotEnvConfig.field_env_vars` / `DotEnvConfig.fields_set`: Read-only load
      state and leaf-local value provenance, including the winning env-var name
      per field, visible inside `post_load()`
    - `DotEnvConfig.with_overrides`: Derive an independent loaded copy with
      selective, validated field overrides (and `overrides=` on `load()` /
      `reload()` layers overrides above the environment cascade)
    - `DotEnvConfig.load_field`: Resolve, coerce, and validate one leaf field
      (top-level or dotted nested path) without loading the rest of the config,
      reusing one resolved `LoadParams` record and one `DotenvLayer` snapshot
      through `params=` and `dotenv_layer=`
    - `DotEnvConfig.load_field_with_source`: The same single-field lookup,
      returning the `FieldSource` that supplied the value alongside it; both
      methods accept `require_explicit=True` to reject a value that would fall
      back to the field's own default
    - `FieldSource`: The literal set of value origins a field's provenance
      can report (`"environ"`, `"dotenv"`, `"dict"`, `"override"`,
      `"default"`)
    - `DotEnvConfig.env_prefix` / `DotEnvConfig.env_selector_var` /
      `DotEnvConfig.extra_policy` / `DotEnvConfig.extra_policy_scope` /
      `DotEnvConfig.extra_ignored_vars` /
      `DotEnvConfig.extra_ignored_prefixes`: Class-level settings for env-var
      prefixing, choosing the cascade environment, unknown-key handling, which
      sources that handling checks, and the exact-name and prefix exemptions
      that keep known non-field variables out of that scan
    - `SecretStr`: String type that hides values in logs
    - `BaseDsn`, `HttpUrl`, `PostgresDsn`, `RedisDsn`: URL/DSN types with
      validation and parsed components, including immutable query parameters
    - `Json`: Type for parsing JSON strings
    - `LoadParams`: Frozen record of resolved load parameters (env, override,
      env_dir, read_dotfiles, read_environ, load_local), as returned by
      `DotEnvConfig.loaded_with()`
    - `resolve_load_params`: Resolve every load knob through the
      argument > environment variable > default tiers
    - `resolve_env_value`: Apply the process-env / dotfile / default
      precedence rule to one variable without loading a config (interpolated
      or raw dotfile view)
    - `FieldInfo`: Field metadata, as returned by `DotEnvConfig.get_fields()`
    - `FieldSpec`: One env-var-bearing leaf of a configuration schema, as
      yielded by `DotEnvConfig.iter_fields()`
    - `DOTENV_KNOB_VARS`: The six env vars that steer `load()`'s behavior knobs
      (`ENV`, `DOTENV_DIR`, `DOTENV_OVERRIDE`, `DOTENV_READ_DOTFILES`,
      `DOTENV_READ_ENVIRON`, `DOTENV_LOAD_LOCAL`), for hermetically scrubbing a
      test environment (`dotenvmodel.testing.isolated_env` does this for you)
    - `EnvScanReport` / `inspect_env_vars`: The names-only recognized /
      ignored / unknown partition of every variable a multi-config scan sees,
      with each name attributed to the scanned source(s) it was found in, and
      the scan that produces it
    - `UnknownEnvVar` / `find_unknown_env_vars`: A variable no scanned config
      class reads, and the multi-config scan that reports them with the source
      each came from and typo suggestions (the unknown-only projection of
      `inspect_env_vars()`)
    - `get_env_var_name`: Compute a field's primary env var name, honouring its
      alias and prefix
    - `get_env_var_names`: Compute every env var name a field reads, in priority
      order — all of its aliases, or its prefixed field name
    - `read_env_files`: Read the merged .env cascade without touching the
      process environment
    - `read_env_file`: Read one explicit .env file hermetically — no sibling
      cascade, no `DOTENV_*` knobs, and no process-environment values by
      default
    - `DotenvLayer`: The layer record (values, base_dir, files, raw_values)
      returned by `read_env_files()` and `read_env_file()`. Call its
      `export_to_environ()` to opt into writing merged values into
      `os.environ` (or another mapping)
    - `describe_configs`: Generate docs for multiple config classes
    - `generate_env_example`: Generate .env.example files
    - `DotEnvConfig.describe_fields`: Return the formatted, redacted
      documentation rows `describe()` renders, as immutable `FieldDescription`
      values
    - `FieldDescription`: One immutable, display-ready field row, with every
      env var name the field reads and its author-declared example
    - `configure_logging`, `disable_logging`: Logging utilities
    - `DotEnvModelError`, `ValidationError`, `MissingFieldError`,
      `TypeCoercionError`, `ConstraintViolationError`, `UnknownFieldError`,
      `MultipleValidationErrors`, `TypeAliasResolutionError`: Exception hierarchy
"""

__version__ = "1.12.0"  # x-release-please-version
__author__ = "AZX, PBC."
__email__ = "oss@azx.io"
__license__ = "MIT"
__url__ = "https://github.com/AZX-PBC-OSS/dotenvmodel"

from dotenvmodel._constants import DOTENV_KNOB_VARS, LOGGER_NAME
from dotenvmodel._schema import FieldSpec
from dotenvmodel.config import DotEnvConfig, FieldSource
from dotenvmodel.describe import FieldDescription, describe_configs, generate_env_example
from dotenvmodel.diagnostics import (
    EnvScanReport,
    UnknownEnvVar,
    find_unknown_env_vars,
    inspect_env_vars,
)
from dotenvmodel.exceptions import (
    ConstraintViolationError,
    DotEnvModelError,
    MissingFieldError,
    MultipleValidationErrors,
    TypeAliasResolutionError,
    TypeCoercionError,
    UnknownFieldError,
    ValidationError,
)
from dotenvmodel.fields import Field, FieldInfo, Required, ValidatorContext, field_validator
from dotenvmodel.loading import (
    DotenvLayer,
    LoadParams,
    get_env_var_name,
    get_env_var_names,
    read_env_file,
    read_env_files,
    resolve_env_value,
    resolve_load_params,
)
from dotenvmodel.logging_config import configure_logging, disable_logging
from dotenvmodel.types import (
    BaseDsn,
    HttpUrl,
    Json,
    PostgresDsn,
    RedisDsn,
    SecretStr,
)

__all__ = [
    "DOTENV_KNOB_VARS",
    "LOGGER_NAME",
    "BaseDsn",
    "ConstraintViolationError",
    "DotEnvConfig",
    "DotEnvModelError",
    "DotenvLayer",
    "EnvScanReport",
    "Field",
    "FieldDescription",
    "FieldInfo",
    "FieldSource",
    "FieldSpec",
    "HttpUrl",
    "Json",
    "LoadParams",
    "MissingFieldError",
    "MultipleValidationErrors",
    "PostgresDsn",
    "RedisDsn",
    "Required",
    "SecretStr",
    "TypeAliasResolutionError",
    "TypeCoercionError",
    "UnknownEnvVar",
    "UnknownFieldError",
    "ValidationError",
    "ValidatorContext",
    "__version__",
    "configure_logging",
    "describe_configs",
    "disable_logging",
    "field_validator",
    "find_unknown_env_vars",
    "generate_env_example",
    "get_env_var_name",
    "get_env_var_names",
    "inspect_env_vars",
    "read_env_file",
    "read_env_files",
    "resolve_env_value",
    "resolve_load_params",
]
