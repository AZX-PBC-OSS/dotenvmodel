# Configuration Documentation

dotenvmodel can generate documentation for your configuration classes in multiple formats. This is useful for onboarding, CI validation, and build tool integration.

## The `describe()` Method

The `describe()` class method generates human-readable documentation showing all environment variables, their types, required status, defaults, descriptions, and validation constraints.

```python
from dotenvmodel import DotEnvConfig, Field


class AppConfig(DotEnvConfig):
    database_url: str = Field(description="PostgreSQL connection string")
    port: int = Field(default=8000, ge=1, le=65535, description="Server port")
    debug: bool = Field(default=False, description="Enable debug mode")
    workers: int = Field(default=4, ge=1, le=16, description="Number of worker processes")


# Generate documentation
print(AppConfig.describe())
```

## Output Formats

`describe()` supports five output formats via the `output_format` parameter.

=== "Table"

    ASCII table — best for terminal output and logging. This is the default.

    ```python
    print(AppConfig.describe(output_format="table"))
    ```

    ```text
    AppConfig
    =========

    +--------------+------+----------+---------+------------------------------+----------------+
    | ENV Variable | Type | Required | Default | Description                  | Constraints    |
    +--------------+------+----------+---------+------------------------------+----------------+
    | DATABASE_URL | str  | Yes      | -       | PostgreSQL connection string | -              |
    | PORT         | int  | No       | 8000    | Server port                  | ge=1, le=65535 |
    | DEBUG        | bool | No       | False   | Enable debug mode            | -              |
    | WORKERS      | int  | No       | 4       | Number of worker processes   | ge=1, le=16    |
    +--------------+------+----------+---------+------------------------------+----------------+
    ```

=== "Markdown"

    Markdown table — perfect for README files and documentation sites.

    ```python
    docs = AppConfig.describe(output_format="markdown")

    # Save to file
    with open("CONFIG.md", "w") as f:
        f.write(docs)
    ```

    The output is a standard Markdown table that renders in GitHub, GitLab, and any Markdown viewer.

=== "JSON"

    JSON schema — ideal for CI validation and programmatic processing.

    ```python
    import json

    config_spec = AppConfig.describe(output_format="json")
    data = json.loads(config_spec)

    # Use for validation, code generation, etc.
    print(data["class_name"])  # "AppConfig"
    print(data["fields"][0]["env_var"])  # "DATABASE_URL"

    # Get required environment variables
    required_vars = [f["env_var"] for f in data["fields"] if f["required"]]
    ```

    Example JSON structure:

    ```json
    {
      "class_name": "AppConfig",
      "env_prefix": "",
      "fields": [
        {
          "env_var": "DATABASE_URL",
          "field_name": "database_url",
          "type_name": "str",
          "required": true,
          "default": "-",
          "description": "PostgreSQL connection string",
          "constraints": "-",
          "separator": ","
        }
      ]
    }
    ```

    A field entry gains an `"example"` key only when the field declares `Field(example=...)`; the eight-key shape above is otherwise unchanged. The key list is fixed rather than derived from an internal record, so no other key ever appears: a field's fallback env var names are documented in `constraints`, not in a separate JSON key.

=== "HTML"

    Styled HTML table — for web documentation and internal wikis.

    ```python
    html_docs = AppConfig.describe(output_format="html")

    # Save to file
    with open("config.html", "w") as f:
        f.write(html_docs)
    ```

=== "Dotenv"

    `.env.example` format — for generating template files for onboarding.

    ```python
    dotenv_docs = AppConfig.describe(output_format="dotenv")
    print(dotenv_docs)
    ```

## Examples and Placeholders

`Field(example=...)` declares a public placeholder for a field: a realistic URL shape, key format, or token template. It is documentation, never a runtime value or a secret default, and it flows through every output format.

```python
from dotenvmodel import DotEnvConfig, Field, SecretStr


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"

    api_url: str = Field(description="API URL", example="https://api.example.com/v1")
    api_key: SecretStr = Field(
        default=SecretStr("change_me_in_production"),
        description="API key",
        example="sk-your-key-here",
    )
    region: str = Field(default="us-east-1", description="Region", example="eu-west-1")
```

**Table, Markdown, and HTML** add a seventh `Example` column when at least one rendered field declares an example. Fields that declare none show `-`, and an explicitly empty example renders as `""` so it stays distinguishable from no example. When no field declares one, these formats omit the column and render exactly as before.

**JSON** adds an `"example"` key only on field objects that declare one, keeping the eight-key field schema untouched everywhere else.

An example is never truncated alongside the other values. `truncate=True` bounds a long description, default, regex, or choices list, but the example keeps its declared length in every renderer, escaped only where that renderer's syntax requires it; only the ASCII table's fixed-width column caps what it displays (see [Truncating Values](#truncating-values)).

**`.env.example`** writes the example on a comment line, so it never pre-fills a required variable's active `VAR=` line:

```bash
# API URL
# Type: str
# Example: APP_API_URL=https://api.example.com/v1
APP_API_URL=

# API key
# Type: SecretStr
# APP_API_KEY=sk-your-key-here

# Region
# Type: str
# Example: APP_REGION=eu-west-1
# APP_REGION="us-east-1"
```

On a sensitive field whose default is masked, the declared example replaces the generic `your_secret_here` placeholder on the commented value line. Omitting `example` keeps `your_secret_here` exactly as before.

An example must be a `str` or `None`; the empty string is valid. Control characters, DEL, the C1 block, and the Unicode line/paragraph separators are rejected with a `ValueError` that never echoes the rejected text, so an example cannot forge a second line in the generated file.

See [Field Definitions](fields.md#example-placeholders) for the declaration options.

## Nested Configurations

A field typed as another `DotEnvConfig` subclass is expanded into its leaves by default. Each leaf gets its own row, its env var is computed with the nested class's own `env_prefix` (never composed with the parent's), and the JSON `field_name` carries the dotted path. The nested field itself is not rendered as a row.

```python
class OIDCSettings(DotEnvConfig):
    env_prefix = "APP_OIDC_"
    issuer: str = Field(default="")
    session_max_age_seconds: int = Field(default=28800)


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    oidc: OIDCSettings = Field(default_factory=OIDCSettings)


json.loads(AppConfig.describe(output_format="json"))["fields"]
# [{"env_var": "APP_OIDC_ISSUER", "field_name": "oidc.issuer", ...},
#  {"env_var": "APP_OIDC_SESSION_MAX_AGE_SECONDS", "field_name": "oidc.session_max_age_seconds", ...}]
```

Pass `recursive=False` to `describe()` or `generate_env_example()` for the shallow, one-row-per-top-level-field output. In that mode a nested section is rendered as one opaque, non-loadable placeholder row (e.g. `# APP_OIDC=OIDCSettings(issuer=None)` showing the section's repr) rather than as settable environment variables — only the recursive output's leaf env vars load back.

`Optional[NestedConfig]` / `NestedConfig | None` is expanded the same way, one leaf row per real env var. When the section may legitimately be absent (`Field()` / `default=None`), its leaves are never reported as required. When the section is explicitly required (`Field(...)`, `Required`, or bare `...`) and has no absentable enclosing section, required leaves inside it are reported as required (and emitted uncommented in `.env.example`); if every leaf inside a required optional section has a default, each leaf stays non-required and carries an `activates required section '<path>'` constraint so both `describe()` and `.env.example` show that at least one variable in that section must be set. `recursive=False` keeps any nested section as one opaque placeholder row.

## Embedding Generated Docs in a Larger Page

Markdown output defaults to a level-2 root heading (`## AppConfig`) so it reads as a standalone section. When the generated table is one part of a larger documentation page, set `heading_level` (1–6) to fit it under that page's own hierarchy, and `group_by_section=True` to give every nested config section its own subheading and table instead of one flat table:

```python
class OIDCSettings(DotEnvConfig):
    env_prefix = "APP_OIDC_"
    issuer: str = Field(default="")


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    port: int = Field(default=8000)
    oidc: OIDCSettings = Field(default_factory=OIDCSettings)


print(AppConfig.describe(output_format="markdown", heading_level=3, group_by_section=True))
```

```markdown
### AppConfig (prefix: `APP_`)

| ENV Variable | Type | Required | Default | Description | Constraints |
|--------------|------|----------|---------|-------------|-------------|
| APP\_PORT | `int` | No | `8000` | \- | - |

#### Section: oidc

| ENV Variable | Type | Required | Default | Description | Constraints |
|--------------|------|----------|---------|-------------|-------------|
| APP\_OIDC\_ISSUER | `str` | No | `""` | \- | - |
```

Section subheadings render one level below the root heading, so `heading_level=6` cannot be combined with `group_by_section=True`; that combination raises `ValueError` instead of collapsing the section titles onto the root level. `heading_level` outside 1–6 raises `ValueError` and a non-`int` (including `bool`) raises `TypeError`.

The same controls exist on `describe_single()` and `describe_configs()`. `group_by_section` is supported by the `markdown` and `dotenv` formats; asking for it with `table`, `html`, or `json` raises `ValueError` rather than silently producing an ungrouped table.

Boolean options on the documentation entry points (`describe()`, `describe_single()`, `describe_configs()`, `describe_fields()`, `generate_env_example()`) and the public renderer/formatter helpers must be real `bool` values. A non-bool such as `"false"`, `0`, or a container raises `TypeError` naming the option and offending type before any schema walk, `default_factory` call, layout `ValueError`, or output write, including for an empty `config_classes`/`config_cls` sequence. `truncate=None` opts into the per-format default on `describe()`, `describe_single()`, `describe_configs()`, `describe_class()`, and `format_default()`, while `describe_fields(truncate=...)`, `render_table(truncate=...)`, and `format_constraints(truncate=...)` accept only a `bool`.

An unknown `output_format` raises `ValueError` before layout validation, any schema walk, `default_factory` call, or output write, including when `describe_configs()` receives an empty sequence. The config class arguments (`describe_single()`'s single class and `describe_configs()`'s sequence) are validated before any rendering or file I/O: a non-class entry, a bare `DotEnvConfig`, a string, or another non-sequence raises `TypeError` naming only the offending type. When validation passes and the `describe_configs()` sequence is empty, the call returns the `"No configuration classes provided."` placeholder.

`include_validators=False` removes every `validator=<name>` entry from the constraints column. The remaining constraints are unchanged, so internal hook names stay out of published documentation without losing the documented rules:

```python
AppConfig.describe(output_format="markdown", include_validators=False)
```

## Inspecting the Schema Programmatically

`describe()` renders documentation; four classmethods expose the same schema as data for tooling. They read the metaclass-assembled field registry, so they agree with what `load()` reads.

```python
class OIDCSettings(DotEnvConfig):
    env_prefix = "APP_OIDC_"
    issuer: str = Field(default="")


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    debug: bool = Field(default=False)
    oidc: OIDCSettings = Field(default_factory=OIDCSettings)


for spec in AppConfig.iter_fields():
    print(spec.dotted_name, spec.env_var, spec.required, spec.sensitive)
# debug APP_DEBUG False False
# oidc.issuer APP_OIDC_ISSUER False False

AppConfig.env_var_names()  # frozenset({'APP_DEBUG', 'APP_OIDC_ISSUER'})
AppConfig.env_prefixes()  # frozenset({'APP_', 'APP_OIDC_'})
```

Each [`FieldSpec`][dotenvmodel._schema.FieldSpec] (importable from `dotenvmodel`) carries `env_vars`, `field_path`, `field_type`, `field_info`, `section_cls`, `strip_strings`, `optional_sections` (the names of any absentable `Nested | None` fields on the leaf's path, which keep `required` false), and `required_section_activation` (dotted paths of explicitly required optional sections on the leaf's path that have no individually required leaf and no absentable enclosing section), plus the derived `env_var` (the primary name), `field_name`, `dotted_name`, `required`, `has_default`, `sensitive`, and `metadata` properties. `field_info` is an isolated snapshot: built-in containers are copied, literal defaults follow their existing deep-copy contract, while opaque metadata values, opaque choice entries, and validator callables are shared references that must be treated as read-only; mutating a shared opaque object can still affect matching, rendering, or loading where it is read. Mutating copied snapshot containers or snapshot attributes cannot change the class schema, loading, redaction, or rendered documentation. `repr(spec)` deliberately omits the type, defaults, and metadata, so logging a spec cannot leak a secret.

Sensitivity is monotonic through the schema. A nested section declared `Field(sensitive=True)` marks every leaf it owns, at any depth, as sensitive: `iter_fields()` reports both `spec.sensitive` and `spec.field_info.sensitive` as `True` for those leaves even when their own declaration does not. `describe()` and `describe_fields()` then mask their defaults, `choices`, and `Literal`/`Enum` members and list `sensitive` in the constraints column, and `generate_env_example()` emits their masked placeholders. Mounting the same section class publicly in one field and sensitively in another keeps the public sibling readable, and the section class used on its own is unaffected.

Pass `recursive=False` to stop at this class's own scalar fields. Unlike `describe(recursive=False)`, a nested section is omitted entirely rather than rendered as an opaque placeholder, because a section class is not an environment variable `load()` reads. `env_var_names()` is the union of every spec's `env_vars` — including every fallback alias — and never includes `env_selector_var`; `env_prefixes()` excludes the empty prefix and includes fieldless prefixed sections. With `recursive=True`, all three raise `ValueError` for a cyclic config tree.

### Rendered Rows as Data

`describe_fields()` returns the rows `describe()` renders for the same options, already formatted and redacted, so a tool can build its own page instead of parsing rendered text:

```python
from dotenvmodel import FieldDescription

for row in AppConfig.describe_fields():
    print(row.env_var, row.type_name, row.required, row.env_vars)
# APP_DEBUG bool False ('APP_DEBUG',)
# APP_OIDC_ISSUER str False ('APP_OIDC_ISSUER',)
```

Each [`FieldDescription`][dotenvmodel.describe.formatters.FieldDescription] (importable from `dotenvmodel`) is immutable and hashable; use `dataclasses.replace()` when a renderer or tool needs a modified copy of a row. It carries `env_var`, `field_name`, `type_name`, `required`, `default`, `description`, `constraints`, `separator`, `fallback_aliases`, `example`, and the derived `env_vars` property. On loadable leaf rows, `env_var`, `fallback_aliases`, and `env_vars` list every environment variable name the field reads, primary first. A sensitive field's default, choices, and type members are already masked, so a row can be logged or embedded without further redaction. `describe_fields(recursive=False)` emits one opaque row per nested section, matching `describe(recursive=False)` — on those shallow section rows, `env_var` and `env_vars` hold display placeholders rather than loadable environment variable names, and `fallback_aliases` is empty. `truncate=True` bounds long descriptions, defaults, and constraints without touching `example`.

Four surfaces answer four different questions, and picking the wrong one either loses data or misleads:

| Question | Use |
|---|---|
| Which env vars would a load read, and what did the field declare? | `iter_fields()`, returning raw typed `FieldSpec` values with the full `FieldInfo` |
| What does the documentation say for this field, formatted and redacted? | `describe_fields()`, returning `FieldDescription` rows |
| Which aliases could this leaf field read, per the schema? | `FieldDescription.env_vars` on a leaf row from `describe_fields()`, or `FieldSpec.env_vars` on an introspection spec |
| Which alias actually supplied the value this instance holds? | `config.field_env_vars` on a loaded instance |

The last two are not interchangeable. `FieldDescription.env_vars` (for leaf rows) and `FieldSpec.env_vars` are class-level declarations: they name every alias in priority order and say nothing about which one ran. `config.field_env_vars` is per-instance runtime provenance: one name per loaded leaf, or `None` when no environment variable supplied it, keyed exactly like `config.field_sources`.

## Extracting Secret Values for Log Scrubbing

`iter_sensitive_values()` returns the plaintext secrets a loaded instance actually holds, so a log scrubber or redaction filter can be seeded from the schema instead of a hand-rolled attribute walk:

```python
from dotenvmodel import DotEnvConfig, Field, PostgresDsn, SecretStr


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    api_key: SecretStr = Field()
    signing_key: str = Field(sensitive=True)
    dsn: PostgresDsn = Field()
    retries: int = Field(default=3)


config = AppConfig.load()
list(config.iter_sensitive_values())
# ['sk-live-...', 'signing-...', 'p%40ss', 'p@ss']
```

Each value is yielded once, in first-seen order (element order for `set`/`frozenset` fields follows Python iteration order). A `SecretStr` field yields its plaintext, a DSN yields its userinfo password and any sensitive `;`-params, query, or fragment credentials both percent-encoded and decoded (and, with `sensitive=True`, its whole URL first), a `sensitive=True` string or collection yields its strings, and `Enum` members and typed containers are descended into. Empty strings are skipped while whitespace-only secrets are kept, non-string scalars are never converted with `str()`, and mapping keys are ignored unless their declared or runtime type is itself secret — a `sensitive=True` `dict[str, str]` yields its values, never its ordinary key names.

The walk is schema-driven and pure: it reads only declared fields (never `post_load()`-computed attributes), logs nothing, coerces nothing, and is safe on a bare or partially populated instance. Pass `recursive=False` to stay at this class's own fields. A leaf under a section declared `Field(sensitive=True)` is treated as `sensitive=True` for this walk, so its strings, typed containers, `Enum` values, and whole DSN URL are yielded exactly as a directly sensitive field's would be. Calling it on a section instance extracted from such a mount (`config.creds.iter_sensitive_values()`) yields that section's own secrets with the same rule, and a section instance grafted under a non-sensitive field of another config still contributes its secrets to that config's walk.

If your scrubber should only see `SecretStr` values and `sensitive=True` fields, pass `include_dsn_credentials=False`. The flag governs credential extraction from runtime `BaseDsn` instances: a plain DSN field then contributes nothing, while a `sensitive=True` DSN still yields its whole URL (so a credential hiding in the URL path stays covered) but never its password, `;`-param, query, or fragment substrings. `SecretStr` and `sensitive=True` values of every other type are unaffected, and the default (`True`) keeps the full extraction shown above.

!!! warning "Handle the result like the secret it is"
    The yielded strings are plaintext. Feed them straight into your scrubber and never log, persist, or embed them in an error message. Scrubber ordering and length policy are yours: values are not sorted by length, so sort them yourself if your scrubber replaces longer secrets first.

`Json[...]` payloads stay outside type-based detection, exactly as they are for masking — declare `Field(sensitive=True)` on any JSON field that may hold secrets.

## Truncating Values

Long values, descriptions, and constraints are truncated in the `table` and `markdown` formats by default; `json`, `dotenv`, and `html` render them in full. The `truncate` keyword overrides this per call:

```python
AppConfig.describe(truncate=True)  # force truncation in every format
AppConfig.describe(truncate=False)  # full values in every format, including table widths
```

The same keyword is accepted by `describe_configs()`.

A declared [`Field(example=...)`](#examples-and-placeholders) is not a value the `truncate` flag bounds. It keeps its declared length in `json`, `dotenv`, `html`, and `markdown` output, in `.env.example` files, and in the rows `describe_fields()` returns, escaped only where a format's own syntax requires it. The ASCII `table` format is the single exception, because a fixed-width column cannot grow to fit a long placeholder: its `Example` column is capped at 25 characters (ending in `...`) under `truncate=None` and `truncate=True`, and renders the full placeholder only under `truncate=False`. This is the same two-layer split long type names follow: the description data stays complete, and only the table renderer bounds the cell.

## File Export

Save documentation directly to files using the `output` parameter. The result is both written to the file and returned.

```python
# Save as markdown
AppConfig.describe(output_format="markdown", output="docs/config.md")

# Save as HTML
AppConfig.describe(output_format="html", output="docs/config.html")

# Save as JSON
AppConfig.describe(output_format="json", output="config-schema.json")

# Generate a reconciled .env.example template (recommended)
AppConfig.generate_env_example(output=".env.example")

# Lossless per-declaration dotenv output (does not deduplicate shared keys)
AppConfig.describe(output_format="dotenv", output="docs/config.env")
```

## Line Endings

Control line endings with the `line_ending` parameter. This is useful for cross-platform compatibility or when generating files for a specific OS.

```python
# Unix line endings
AppConfig.describe(output_format="markdown", line_ending="\n")

# Windows line endings
AppConfig.describe(output_format="markdown", line_ending="\r\n")

# Classic Mac line endings
AppConfig.describe(output_format="markdown", line_ending="\r")
```

If `line_ending` is `None` (default), the platform default (`os.linesep`) is used. `generate_env_example()` accepts the same keyword.

## Generating `.env.example` Files

The `generate_env_example()` method renders the dotenv format as a template file with type information, constraints, examples, and helpful comments. Unlike `describe(output_format="dotenv")`, it also reconciles duplicate primary variables and annotates primary keys that double as another field's fallback alias as described below.

```python
from dotenvmodel import DotEnvConfig, Field, SecretStr


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"

    api_key: str = Field(min_length=32, max_length=64, description="API key for external service")
    port: int = Field(default=8000, ge=1, le=65535, description="Server port number")
    database_password: SecretStr = Field(
        default=SecretStr("change_me_in_production"),
        min_length=8,
        description="Database connection password",
    )
    allowed_hosts: list[str] = Field(
        default_factory=list,
        separator=";",
        max_items=10,
        description="Allowed hostnames for CORS",
    )


# Generate and print .env.example
print(AppConfig.generate_env_example())

# Or save directly to file
AppConfig.generate_env_example(output=".env.example")
```

Example output:

```bash
# Configuration for AppConfig
# All variables prefixed with: APP_

# API key for external service
# Type: str | Constraints: min_length=32, max_length=64
# Example: APP_API_KEY=your_value_here
APP_API_KEY=

# Server port number
# Type: int | Constraints: ge=1, le=65535
# APP_PORT=8000

# Database connection password
# Type: SecretStr | Constraints: min_length=8
# APP_DATABASE_PASSWORD=your_secret_here

# Allowed hostnames for CORS
# Type: list[str] | Constraints: max_items=10, separator=';'
# Example: APP_ALLOWED_HOSTS=value1;value2;value3
# APP_ALLOWED_HOSTS=
```

The `.env.example` file includes:

- **Type information** — Shows the expected Python type
- **Parsing hints** — Explains how to format complex types (e.g., comma-separated values for lists)
- **Constraints** — Documents validation rules (min/max length, numeric ranges, etc.), including an exact `Field(multiple_of=...)` step (`multiple_of=256`), a bare `reject_blank` on a `Field(reject_blank=True)` string field, and the non-default `Path` options on a field that can use them: `resolve_path=False`, `resolve_relative_to='env_dir'`, `require_exists=True`, `require_file=True`, and `require_dir=True`. A kind flag already implies existence, so `require_exists` is not repeated beside it, and a default `Path` setting adds nothing to the column. A `Field(drop_empty=True)` collection lists `drop_empty`.
- **Examples** — Shows an author-declared `Field(example=...)` for any field, and generic type-based examples for required fields and empty collection defaults (a field with a real default shows it on its own commented line instead)
- **Commented defaults** — Optional fields are commented out with their default values. A `Field(drop_empty=True)` collection whose default contains a blank item renders `<<set per environment>>` instead, because a line that repeated the blank segment would reload with that item dropped.
- **Secret handling** — `SecretStr` and DSN values are masked, including inside collections and `Enum` members; on a `Field(sensitive=True)` field the default, declared `Enum`/`Literal` member values, and `choices` render `<secret>`, and the field is listed as `sensitive` in the constraints column (an exactly empty default — `""`, an empty `SecretStr`, or an empty collection — carries no secret material and renders unmasked; whitespace-only defaults stay masked)

### Formatting Controls

`generate_env_example()` accepts keywords that tune the template for a specific workflow:

| Option | Default | Effect |
|---|---|---|
| `output` | `None` | File path to write as well as return. |
| `recursive` | `True` | Descend into nested config sections and emit each leaf's real env var. |
| `line_ending` | platform default | Line ending used throughout the file. |
| `comment_required` | `False` | Write a required field's value line as `# VAR=` instead of active `VAR=`. |
| `include_header` | `True` | Emit the `# Configuration for ...` / prefix banner. |
| `include_descriptions` | `True` | Emit each field's description comment above the variable. Type and constraint comments always stay. |
| `include_examples` | `True` | Emit generic and author-declared `# Example:` hint lines. A sensitive field's masked placeholder value line (e.g. `# API_KEY=your_secret_here`) is kept either way, so disabling examples never reveals secret material. |
| `include_validators` | `True` | Include `validator=<name>` in the constraints comment. |
| `group_by_section` | `False` | Emit a `# Section: <dotted>` banner before each nested section. |

```python
class DatabaseConfig(DotEnvConfig):
    env_prefix = "DB_"
    host: str = Field(description="Database host")


class AppConfig(DotEnvConfig):
    env_prefix = "APP_"
    api_key: str = Field(description="API key")
    port: int = Field(default=8000, ge=1, le=65535)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)


print(
    AppConfig.generate_env_example(
        comment_required=True,
        include_header=False,
        include_validators=False,
        group_by_section=True,
    )
)
```

```bash
# API key
# Type: str
# Example: APP_API_KEY=your_value_here
# APP_API_KEY=

# Type: int | Constraints: ge=1, le=65535
# APP_PORT=8000

# Section: database

# Database host
# Type: str
# Example: DB_HOST=your_value_here
# DB_HOST=
```

With `comment_required=True`, a required variable is still documented but commented out, leaving it unset rather than supplying an empty string. Real required values must still be provided before loading. `include_descriptions=False` strips the description comments for a compact template; `include_examples=False` strips the `# Example:` hint lines. `group_by_section=True` only changes output with `recursive=True`; with `recursive=False` a nested section is already a single opaque row, so there are no leaf sections to group.

### Combining Multiple Configurations

Pass a sequence of independent config roots to render one `.env.example` for an application with several configuration groups. Every entry is validated before any rendering or file I/O, and the blocks appear in the order given, separated by one blank line:

```python
from dotenvmodel import DotEnvConfig, Field, generate_env_example


class ApiConfig(DotEnvConfig):
    env_prefix = "API_"
    host: str = Field(default="0.0.0.0", description="API bind address")
    port: int = Field(default=8000, description="API port")


class WorkerConfig(DotEnvConfig):
    env_prefix = "WORKER_"
    concurrency: int = Field(default=4, description="Worker concurrency")
    queue_url: str = Field(description="Task queue URL")


generate_env_example(
    [ApiConfig, WorkerConfig],
    output=".env.example",
    comment_required=True,
)
```

Each class keeps its own `# Configuration for ...` header and prefix scope. An empty sequence returns `""`. The same call through `AppConfig.generate_env_example()` remains the single-class form and matches `AppConfig.describe(output_format="dotenv")` whenever that class declares each primary variable once and no fallback-alias coupling annotations apply; duplicate primary declarations are merged and primary keys that also act as another field's fallback alias receive a coupling note in the template, while `describe()` stays lossless and documents every declaration without reconciliation notes. Shared options such as `recursive`, `line_ending`, `include_validators`, and `group_by_section` produce identical output. A non-class entry, a bare `DotEnvConfig`, a string, or a mapping raises `TypeError` naming only the offending type.

### Shared Variables Across Configurations

An application often declares the same primary environment variable in more than one place: two roots that nest the same section, two services that both declare `DATABASE_URL`, or two fields of one flattened config whose names collide. `generate_env_example()` writes each primary env var exactly once, at its first occurrence, so copying the template to `.env` produces no duplicate keys, and a `default_factory` reached through the same shared or inherited declaration runs once instead of once per occurrence.

Compatible declarations merge into one entry:

- **Sensitivity tightens.** If any declaration is `Field(sensitive=True)`, the retained entry renders as sensitive whichever class came first: its default, `Enum` and `Literal` members, and `choices` are masked, and the constraints name `sensitive`. A section declared `Field(sensitive=True)` passes that sensitivity to every leaf it owns, so mounting one shared section publicly in one root and sensitively in another tightens the shared leaf's entry in either order.
- **Requiredness promotes.** If any declaration is required, the entry is a required `VAR=` line (`# VAR=` with `comment_required=True`) presented from the first required declaration's type and constraints, so an optional sibling's default is discarded rather than documented as the value.
- **Ownership is named.** The retained entry keeps the first occurrence's position, description, and example, and an `# Also used by: ...` comment names every other consumer that declares it: the config root when that declaration sits in another root's block — including a root whose own block deduplication pruned entirely — the nested section class when another section lives in the same block, or `ClassName.field_name` when a distinct second field on the same class resolves to the same variable. A later declaration that required the variable is marked as `Other (required)`.
- **Activated sections are enumerated.** A merged entry whose declarations sit under explicitly required optional sections names every such section path (`activates required section 'db'`), because setting the retained variable activates each of them from its own root.
- **Path requirements compare in their load form.** `require_file` and `require_dir` already imply `require_exists`, so a declaration that also spells out `require_exists=True` merges with one that names only the kind flag. Declarations that genuinely differ still fail closed: a different resolution (`resolve_path=False` or `resolve_relative_to="env_dir"`) or a different required kind (`require_file=True` beside `require_dir=True`) is reported as a constraint difference.

```python
from dotenvmodel import DotEnvConfig, Field, PostgresDsn


class ServiceConfig(DotEnvConfig):
    env_prefix = "SVC_"
    database_url: PostgresDsn = Field(alias="DATABASE_URL", description="Primary database")


class HealthConfig(DotEnvConfig):
    env_prefix = "HEALTH_"
    database_url: PostgresDsn | None = Field(alias="DATABASE_URL", default=None)


generate_env_example([ServiceConfig, HealthConfig], output=".env.example")
```

```bash
# Configuration for ServiceConfig
# Top-level env_prefix: SVC_

# Primary database
# Type: PostgresDsn
# Also used by: HealthConfig
DATABASE_URL=
```

A name that is another entry's fallback alias stays a separate primary entry, so both variables are documented and each has exactly one assignment; the alias entry names the primary it belongs to (`# Fallback alias for DB_URL in ApiConfig`). Declarations that genuinely disagree — different types, constraints, separators, fallback aliases, or comparable non-secret defaults — fail closed with a `ValueError` naming the variable, the declaring classes (or fields), and the differing dimensions, before `output` is written. That message never includes values, defaults, or examples. Independent nondeterministic `default_factory` declarations therefore conflict and fail closed, whereas a single shared or inherited declaration invokes its factory once.

`describe()` and `describe_configs()` stay lossless: they document every declaration of every class, including a variable two classes share.

### How default values are rendered

Defaults render in the format dotenvmodel itself parses, so uncommenting a default line round-trips — for joined collections, `dict` pairs, JSON, `Enum` values, and unquoted strings for non-`str` fields — as long as no value contains the field's `separator`, no `dict` key contains `=` (a value containing `=` round-trips fine: pairs split on the first `=` only), and no value contains `${` unless the field's default is a literal `str`, a `Literal` `str` value, or a `Literal` `bytes` value. `a,b` parses back as `["a", "b"]`, but a value that itself contains a comma would split incorrectly. For data whose values may contain the delimiter, use a `Json[...]` field instead. On non-`Json[...]` fields, `timedelta`, `datetime`, `date`, `Decimal`, and `UUID` defaults render in their `.env` wire forms — ISO-8601 durations (`PT30M`, `P1D`), `isoformat()` timestamps and dates (`2025-06-01T00:00:00`, `2025-01-15`), `str(Decimal)` strings (preserving precision, exponent notation, and `Infinity`/`NaN`), and canonical UUID strings — both top-level and as `list`/`set`/`tuple` items and `dict` keys and values, so uncommenting them loads back the exact typed value. The `table`, `markdown`, `html`, and `json` formats keep the 1.x display rendering for these types (`1:00:00`, `datetime.datetime(2024, 1, 1, 12, 30)`, `Decimal('19.99')`, `UUID('...')`); only the `dotenv` format departs from it. `Enum` members render as their value strings — including mixed-in enums (`class DurationChoice(timedelta, Enum)`) and plain enums wrapping scalars — which is the form the loader matches on reload, whatever the member wraps. A `Path` default renders `Path('/tmp/data')` in the display formats; the `dotenv` format renders the plain path (`/tmp/data`) so an uncommented example loads back (paths are resolved to absolute paths at load time by default). A path containing dotenv-significant characters is quoted, and one containing `${` is emitted with the doubled-brace escape (`/srv/${{HOST}`), so the interpolator leaves it literal instead of resolving it. That escape covers a top-level `Path` default, a top-level `Literal` `str` default, and a `Literal` `bytes` default (top-level and as a collection item). `load()` interpolates a plain literal `str` default as a template but leaves every other kind verbatim, so any other default containing `${` — a collection, `dict`, `Json[...]`, `Enum`, or `default_factory` value — is emitted unescaped and the file layer resolves it on reload: keep `${` out of those defaults, or set the value through the environment.

- `list`, `set`, and `tuple` defaults are joined with the field's `separator` (e.g. `a,b` or `a;b`); `set` items are sorted so generated files are deterministic; an empty collection renders as an empty value, not `[]` (which would parse back as `["[]"]`), except that an empty fixed-length tuple with a non-zero declared arity uses the placeholder because its blank line cannot reload as that tuple
- `dict` defaults render as `key=value` pairs, e.g. `cpu=4,mem=2`; keys use the same item rendering as values in all formats (`table`, `markdown`, `html`, `json`, and `dotenv`), so `Enum` keys unwrap to their values and sensitive key instances (`SecretStr`, DSN) mask/redact rather than printing secrets
- `Json[...]` fields with `list` or `dict` defaults render as JSON, e.g. `{"beta": true}`; non-JSON scalar defaults (such as `Json[Decimal]`) stay display-only (`repr`) and fail coercion loudly if uncommented rather than silently changing type on reload
- `Enum` members render as their values, including members inside collections; members wrapping `SecretStr` or DSN values render masked/redacted like their scalar counterparts, and an enum with any secret-wrapping member masks its plain string members as `<secret>` too — the schema treats the whole enum as secret-bearing
- A `Literal` `bytes` default renders its UTF-8 spelling in the `dotenv` format — the form member matching reads back — JSON-quoted top-level (`# MARKER="x"` for `Literal[b"x"]`) and bare inside a collection (`# MARKERS=x`); the display formats keep the `repr` (`b'x'`)
- Round-tripping holds for untruncated output only: `dotenv` output is untruncated by default, but forcing `truncate=True` can cut a rendered value so it no longer parses. A `datetime` with a dynamic `tzinfo` (such as `ZoneInfo`) serializes as its UTC offset at generation time and loads back with a fixed offset — the instant is equal, but zone identity and `fold` do not survive
- Statically typed sensitive collections (`list[SecretStr]`, `set[PostgresDsn]`, `dict[str, SecretStr]`, …) mask the whole default as `<secret>` (becoming `your_secret_here` in `.env.example`), while an empty collection still renders as an empty value; loosely typed collections (`list`, `list[object]`, `dict[object, str]`) holding `SecretStr` or DSN instances mask or redact those elements or keys individually
- A `None` default renders as an empty `# KEY=` line when that line reloads as the declared default: env files cannot express `None`, and `KEY=None` would fail coercion for non-str fields when uncommented (`Optional` fields map an empty value back to `None`). If the empty line would instead reload as a declared blank member or an empty collection, the field uses the placeholder
- A `default_factory` is invoked once per render and its result is rendered with the same rules — you never see a `<<lambda()>>` callable repr. Generation and `describe()` therefore **execute** the factory: side-effecting or expensive factories run at generation time
- A factory that raises during generation — or a default that cannot be rendered (e.g. a non-serializable `Json[...]` value) — logs a warning and renders a placeholder comment, e.g. `# KEY=<<set per environment>>` (never as an example value). The JSON output format emits the `"<<set per environment>>"` string as its documented sentinel for unrenderable defaults. A `Literal`, `Enum`, or unquoted collection default whose rendered spelling would not reload as the same value renders the same placeholder with no warning, because it is a rendering result rather than a failure. This includes exact `str` precedence, ambiguous multi-type matches, unquoted text that dotenv would trim or parse as a quote/comment (such as `a # b` or leading/trailing whitespace in an `Enum`, `Literal`, or `list[str]` default), a blank non-string member capturing a non-Optional `None` default's empty line, and empty or `None` collection items (see [Literal Types](types.md#literal-types)). A direct `Enum` `None` default with an empty member uses the placeholder for the same reason: its empty example line would otherwise load that member instead of `None`. A default on a field with `mode="before"` hooks also uses the placeholder: those hooks transform external values but never the declared default, so generation cannot predict the reloaded result

## Documenting Multiple Configurations

Use `describe_configs()` to document multiple config classes in a single output. Each class is shown as a separate section. It accepts any sequence of classes - a list, a tuple, or a custom `Sequence` - read in order and never modified. Every entry is validated before any rendering or file I/O: a non-class entry or a bare `DotEnvConfig` raises `TypeError` naming only the offending type, and a non-sequence argument such as a string or mapping is rejected the same way. When validation passes and the sequence is empty, the call returns the `"No configuration classes provided."` placeholder.

```python
from dotenvmodel import DotEnvConfig, Field, describe_configs


class DatabaseConfig(DotEnvConfig):
    env_prefix = "DB_"
    host: str = Field(description="Database host")
    port: int = Field(default=5432, description="Database port")


class RedisConfig(DotEnvConfig):
    env_prefix = "REDIS_"
    host: str = Field(description="Redis host")
    port: int = Field(default=6379, description="Redis port")


# Generate documentation for all configs
all_docs = describe_configs([DatabaseConfig, RedisConfig], output_format="markdown")
print(all_docs)

# Save to file
describe_configs(
    [DatabaseConfig, RedisConfig, AppConfig],
    output_format="markdown",
    output="docs/configuration.md",
)
```

## Practical Use Cases

### Developer Onboarding

Generate `.env.example` files automatically so new developers know exactly what to configure:

```python
# Generate .env.example with helpful comments and type information
AppConfig.generate_env_example(output=".env.example")

# Or combine every configuration root into one template
from dotenvmodel import generate_env_example

generate_env_example([AppConfig, DatabaseConfig, RedisConfig], output=".env.example")
```

### CI Configuration Validation

Use the JSON output to validate that all required environment variables are set before deployment:

```python
import json
import os

# Get required environment variables from config schema
spec = json.loads(AppConfig.describe(output_format="json"))
required_vars = [f["env_var"] for f in spec["fields"] if f["required"]]

# Validate all required vars are set
missing = [var for var in required_vars if var not in os.environ]
if missing:
    print(f"ERROR: Missing required environment variables: {', '.join(missing)}")
    exit(1)
```

### Build Tool Integration

Generate documentation as part of your build process:

```python
# build_docs.py - Run during build process
from your_app.config import AppConfig, DatabaseConfig

# Generate .env.example for repository
AppConfig.generate_env_example(output=".env.example")

# Generate markdown docs
AppConfig.describe(output_format="markdown", output="docs/CONFIG.md")

# Generate HTML for internal wiki
AppConfig.describe(output_format="html", output="docs/config.html")

print("Configuration documentation generated")
```

### Display Configuration Reference in Development

Show configuration details when running in development mode:

```python
import os

# Display configuration reference in development mode
if os.getenv("ENV") == "dev":
    print("\n" + "=" * 80)
    print("CONFIGURATION REFERENCE")
    print("=" * 80)
    print(AppConfig.describe())
    print("=" * 80 + "\n")
```

## See Also

- [Describe API Reference](../api-reference/describe.md) — `describe_single()`, `describe_configs()`, `generate_env_example()`, and `FieldDescription`
- [DotEnvConfig API Reference](../api-reference/config.md) — `describe()`, `describe_fields()`, and `generate_env_example()` class methods
- [Field Definitions](fields.md) — `description` parameter for documenting fields
- [Environment Prefixes](prefixes.md) — Prefixes are reflected in documentation output
