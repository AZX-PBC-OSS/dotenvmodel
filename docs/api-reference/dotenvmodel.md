# Package Overview

The `dotenvmodel` package provides type-safe environment configuration with automatic `.env` file loading.

## Exports

The package exports the following public API:

- [`DotEnvConfig`][dotenvmodel.config.DotEnvConfig]: Base class for configuration
- [`Field`][dotenvmodel.fields.Field]: Define fields with validation and defaults
- [`Required`][dotenvmodel.fields.Required]: Sentinel for required fields
- [`ValidatorContext`][dotenvmodel.fields.ValidatorContext]: Context passed to `Field(validator=...)` hooks
- [`field_validator`][dotenvmodel.fields.field_validator]: Decorator attaching a custom validator hook to a field by name, with `mode="before"`/`"after"` control
- [`SecretStr`][dotenvmodel.types.SecretStr]: String type that hides secrets in logs
- [`BaseDsn`][dotenvmodel.types.BaseDsn]: Base class for URL/DSN types, for defining custom DSNs with validated schemes and parsed components
- [`HttpUrl`][dotenvmodel.types.HttpUrl]: HTTP/HTTPS URL type
- [`PostgresDsn`][dotenvmodel.types.PostgresDsn]: PostgreSQL DSN type
- [`RedisDsn`][dotenvmodel.types.RedisDsn]: Redis DSN type
- [`Json`][dotenvmodel.types.Json]: JSON parsing type
- [`LoadParams`][dotenvmodel.loading.LoadParams]: Resolved load parameters, as returned by `DotEnvConfig.loaded_with()`
- [`resolve_load_params`][dotenvmodel.loading.resolve_load_params]: Resolve every load knob through the argument > environment variable > default tiers
- [`resolve_env_value`][dotenvmodel.loading.resolve_env_value]: Apply the process-env / dotfile / default precedence rule to one variable without loading a config (reading either interpolated or raw dotfile values)
- [`FieldInfo`][dotenvmodel.fields.FieldInfo]: Field metadata, as returned by `DotEnvConfig.get_fields()`
- [`FieldDescription`][dotenvmodel.describe.formatters.FieldDescription]: One immutable, display-ready field row, as returned by `DotEnvConfig.describe_fields()`; carries every env var name the field reads in `env_vars` along with its formatted, redacted values
- [`FieldSpec`][dotenvmodel._schema.FieldSpec]: One env-var-bearing leaf of a configuration schema, as yielded by `DotEnvConfig.iter_fields()`
- [`FieldSource`][dotenvmodel.config.FieldSource]: The layer that supplied a field's value (`"environ"`, `"dotenv"`, `"dict"`, `"override"`, or `"default"`), as reported by `DotEnvConfig.field_sources`, whose winning env-var names `DotEnvConfig.field_env_vars` reports
- [`UnknownEnvVar`][dotenvmodel.diagnostics.UnknownEnvVar]: One variable no scanned config class reads, as returned by `find_unknown_env_vars()` and the `unknown` bucket of `inspect_env_vars()`
- [`EnvScanReport`][dotenvmodel.diagnostics.EnvScanReport]: The names-only recognized / ignored / unknown partition returned by `inspect_env_vars()`, with each name attributed to the scanned source(s) it was found in
- [`inspect_env_vars`][dotenvmodel.diagnostics.inspect_env_vars]: Scan the process environment and `.env` cascade across several config classes and partition every candidate into recognized, ignored, and unknown names
- [`find_unknown_env_vars`][dotenvmodel.diagnostics.find_unknown_env_vars]: The unknown-only projection of `inspect_env_vars()`, returning the variables none of the scanned classes reads
- [`get_env_var_name`][dotenvmodel.loading.get_env_var_name]: Compute a field's primary env var name, honouring its alias and prefix
- [`get_env_var_names`][dotenvmodel.loading.get_env_var_names]: Compute every env var name a field reads, in priority order — all of its aliases, or its prefixed field name
- [`read_env_files`][dotenvmodel.loading.read_env_files]: Read the merged `.env` cascade without touching `os.environ`, optionally reusing a load's `LoadParams` and skipping dotfiles entirely
- [`read_env_file`][dotenvmodel.loading.read_env_file]: Read one explicit `.env` file hermetically — no sibling cascade, no `DOTENV_*` knobs, and no process-environment values by default
- [`DotenvLayer`][dotenvmodel.loading.DotenvLayer]: The layer record (values, base_dir, files, raw_values) returned by `read_env_files()` and `read_env_file()`; its `export_to_environ()` is the explicit opt-in write into an environment mapping
- [`describe_configs`][dotenvmodel.describe.describe_configs]: Document multiple configs
- [`generate_env_example`][dotenvmodel.describe.generate_env_example]: Generate .env.example
- [`configure_logging`][dotenvmodel.logging_config.configure_logging]: Enable logging
- [`disable_logging`][dotenvmodel.logging_config.disable_logging]: Disable logging
- [`LOGGER_NAME`][dotenvmodel._constants]: Logger name constant (`"dotenvmodel"`)
- [`DOTENV_KNOB_VARS`][dotenvmodel._constants]: The six environment variables that resolve `load()` behavior knobs, for hermetically scrubbing a test's environment (see `dotenvmodel.testing.isolated_env`)
- [`DotEnvModelError`][dotenvmodel.exceptions.DotEnvModelError]: Base exception
- [`ValidationError`][dotenvmodel.exceptions.ValidationError]: Validation failure
- [`MissingFieldError`][dotenvmodel.exceptions.MissingFieldError]: Missing required field
- [`TypeCoercionError`][dotenvmodel.exceptions.TypeCoercionError]: Type coercion failure
- [`ConstraintViolationError`][dotenvmodel.exceptions.ConstraintViolationError]: Constraint violation
- [`UnknownFieldError`][dotenvmodel.exceptions.UnknownFieldError]: Unknown env var under `extra_policy="forbid"`
- [`MultipleValidationErrors`][dotenvmodel.exceptions.MultipleValidationErrors]: Multiple errors
- [`TypeAliasResolutionError`][dotenvmodel.exceptions.TypeAliasResolutionError]: Type alias expansion failure

## Module Reference

::: dotenvmodel
