# Field Definitions

Every configuration field in a `DotEnvConfig` subclass is declared with a type annotation and a `Field()` descriptor (or the `Required` sentinel). This page covers all the ways to define fields, set defaults, use aliases, and document your configuration.

For the complete API reference, see [Fields API](../api-reference/fields.md).

---

## The `Field()` Function

`Field()` returns a `FieldInfo` instance that the metaclass uses to discover and process your fields. It accepts a positional `default` argument plus keyword-only constraints and options.

```python
from dotenvmodel import DotEnvConfig, Field


class Config(DotEnvConfig):
    # Required field (no default)
    database_url: str = Field()

    # Optional with default
    debug: bool = Field(default=False)

    # With validation constraints
    port: int = Field(default=8000, ge=1, le=65535)
```

### Parameters

| Parameter | Type | Description |
|-----------|------|-------------|
| `default` | `Any` | Default value if the env var is not set. Omit for required non-`Optional` fields (`Optional[T]` defaults to `None`), or pass `...` (ellipsis) to mark any field — including `Optional[T]` — explicitly required. |
| `default_factory` | `Callable[[], Any] \| None` | Callable that returns a default value. Use for mutable defaults (`list`, `dict`, `set`). Must be callable, and cannot be combined with `default` (including `...`). |
| `alias` | `str \| Sequence[str] \| None` | Alternative environment variable name, or an ordered list of fallback names. Overrides `env_prefix`. |
| `description` | `str \| None` | Human-readable description shown in `describe()` output and `.env.example` files. |
| `example` | `str \| None` | Author-declared public placeholder shown in the `Example` column of table, markdown, and HTML output and in generated `.env.example` files. The empty string is valid. Control characters and Unicode line separators are rejected. Never read from a runtime value or a secret default. |
| `metadata` | `Mapping[str, Any] \| None` | Read-only, user-defined tags (for example ownership or classification). Keys must be `str`. Never rendered in `describe()`, `.env.example`, or any `repr()`. |
| `ge` | `int \| float \| Decimal \| timedelta \| datetime \| date \| None` | Greater-than-or-equal (`>=`) constraint. The bound's value family must match the field type. |
| `le` | `int \| float \| Decimal \| timedelta \| datetime \| date \| None` | Less-than-or-equal (`<=`) constraint. The bound's value family must match the field type. |
| `gt` | `int \| float \| Decimal \| timedelta \| datetime \| date \| None` | Greater-than (`>`) constraint. The bound's value family must match the field type. |
| `lt` | `int \| float \| Decimal \| timedelta \| datetime \| date \| None` | Less-than (`<`) constraint. The bound's value family must match the field type. |
| `multiple_of` | `int \| float \| Decimal \| None` | Exact divisibility step: the value must be an integer multiple of this positive, finite number. For `int`, `float`, `Decimal`, their `Optional` forms, and disjoint `Literal \| Scalar` unions with one of those scalar arms. See [Multiple-Of Steps](validation.md#multiple-of-steps). |
| `min_length` | `int \| None` | Minimum string length (inclusive). For `str` and `SecretStr`. |
| `max_length` | `int \| None` | Maximum string length (inclusive). For `str` and `SecretStr`. |
| `regex` | `str \| None` | Regular expression pattern the string must match. |
| `starts_with` | `str \| None` | Required string prefix. For `str` and `SecretStr`. |
| `ends_with` | `str \| None` | Required string suffix. For `str` and `SecretStr`. |
| `reject_blank` | `bool` | Reject a resolved value that is empty or contains only Unicode whitespace. For exact `str` and `SecretStr` (including their `Optional` forms and type aliases); an unsupported resolvable annotation raises `TypeError` at class definition, while a deferred alias that resolves to one raises `TypeCoercionError` at load. Default: `False`. See [Blank Rejection](validation.md#blank-rejection). |
| `strip` | `bool \| str \| re.Pattern \| None` | Strip mode applied to the raw string before coercion. `None` inherits the class-level `strip_strings`; `True` strips whitespace; `False` disables; a non-empty `str` is a char set (`value.strip(chars)`); a compiled pattern removes every match. |
| `choices` | `Sequence[Any] \| None` | Allowed values, as a list, tuple, or any other sequence (validated after type coercion). Stored as a `list` snapshot on `FieldInfo.choices`, with nested built-in containers copied, so mutating the sequence or its nested containers afterwards does not change the field's allowed values. Opaque entries are shared references. `str`/`bytes`-like, set, dict, generator, and scalar values are rejected with `TypeError`. |
| `case_sensitive` | `bool` | Whether plain-string matching for `choices` and `Literal[...]` is case-sensitive. `False` matches inputs with `str.casefold()` and normalizes them to the declared spelling. Default: `True`. See [Case-Insensitive Matching](#case-insensitive-matching). |
| `validator` | `Callable[[Any, ValidatorContext], Any] \| None` | Custom hook receiving the coerced, validated value plus context; its return value becomes the final value. |
| `min_items` | `int \| None` | Minimum items in a collection (`list`, `set`, `tuple`, `dict`). |
| `max_items` | `int \| None` | Maximum items in a collection (`list`, `set`, `tuple`, `dict`). |
| `uuid_version` | `int \| None` | Required UUID version (`1`, `3`, `4`, or `5`). |
| `separator` | `str` | Non-empty delimiter string for parsing `list`/`set`/`tuple`/`dict` from a string. Multi-character delimiters are supported. Default: `","`. |
| `drop_empty` | `bool` | Drop blank items a leading, trailing, or repeated separator leaves in a delimited `list`, `set`, or variadic `tuple` (default `False`). Applies only to those annotations, the unparameterized `typing.List`/`typing.Set`/`typing.Tuple` spellings, and their `Optional` forms. See [Dropping Empty Items](types.md#dropping-empty-items). |
| `url_unquote` | `bool \| None` | Whether to URL-unquote `SecretStr` values. `None` (default) inherits the class-level `url_unquote_secrets`; `True` decodes; `False` keeps the value percent-encoded. |
| `interpolate` | `bool \| None` | Whether `${VAR}` / `${VAR:-default}` references in dotfile values and in this field's literal string default are resolved. `None` (default) inherits the class-level `interpolate_values`; `False` keeps the text as written. |
| `finite` | `bool \| None` | Tri-state finiteness override for `float`/`Decimal` values, including a disjoint literal union whose scalar arm is one of them: whether the field rejects `NaN` and `±inf`. `None` (default) inherits the class-level `allow_non_finite`; `True` requires a finite value; `False` accepts non-finite values on an unbounded field. See [Numeric Finiteness](#numeric-finiteness). |
| `resolve_path` | `bool` | Whether to resolve `Path` values (`expanduser` + `resolve`). Default: `True`. |
| `require_exists` | `bool` | Whether a `Path` field must point to an existing path. Default: `False`. |
| `require_file` | `bool` | Whether a `Path` field must point to a regular file (or a symlink to one). Implies `require_exists`. Default: `False`. |
| `require_dir` | `bool` | Whether a `Path` field must point to a directory (or a symlink to one). Implies `require_exists`; cannot be combined with `require_file`. Default: `False`. |
| `resolve_relative_to` | `"cwd"` or `"env_dir"` | The directory a relative `Path` value anchors to: the working directory (default) or the load's resolved `env_dir`. Requires `resolve_path=True`. |
| `sensitive` | `bool` | Mask the field's value in errors, `repr()`, `describe()`, and `.env.example` output, without changing its runtime type. Default: `False`. |

!!! info "Validation parameters"
    The validation parameters (`ge`, `le`, `gt`, `lt`, `multiple_of`, `min_length`, `max_length`, `regex`, `starts_with`, `ends_with`, `reject_blank`, `choices`, `case_sensitive`, `validator`, `min_items`, `max_items`, `uuid_version`) are documented in detail in the [Validation guide](validation.md).

---

## Sensitive Fields

`Field(sensitive=True)` masks a field's value on the display and error surfaces listed below without changing its runtime type. Use it when a secret is declared as a plain `str` (or another plain type) and you do not want the `SecretStr` wrapper.

```python
class Config(DotEnvConfig):
    api_key: str = Field(sensitive=True, min_length=32)
    signing_secret: str = Field(default="...", sensitive=True)


config = Config.load_from_dict({"API_KEY": "hunter2-with-at-least-32-characters"})
config.api_key  # 'hunter2-with-at-least-32-characters' — a plain str, unchanged
type(config.api_key)  # <class 'str'>
repr(config)  # Config(api_key='**********', signing_secret='**********')
```

The flag covers:

- Constraint and coercion errors, including `MultipleValidationErrors`: the error's `value` and message show `**********`, and no plaintext survives in the exception chain.
- `validator` hook failures: they use the generic `validator=<name> rejected the value` diagnostic with no exception chaining, exactly like `SecretStr`/DSN fields — unless the hook raises an exact `ValidationError`/`ConstraintViolationError` with `safe_message=True` and `value=None` to surface a secret-free curated `error_msg`.
- `repr(config)` — a present, non-`None` value renders as `field_name='**********'` (a plain mask string, never a `SecretStr`).
- `repr(FieldInfo)` — a literal default renders as `default=<secret>`, a non-empty `choices` renders as `choices=<secret>`, plus `sensitive=True`.
- `describe()` and `generate_env_example()` — a non-`None` default carrying secret material renders as `<secret>`, declared `Enum`/`Literal` member values and `choices` entries render as `<secret>` in the type and constraints columns, an optional field emits `# KEY=your_secret_here`, a required field keeps the normal `KEY=` line, and the constraints column lists `sensitive`. An exactly empty default carries no secret material and renders unmasked: an empty string or `SecretStr` renders as `""` / `# KEY=""`, while an empty `list`/`set`/`tuple`/`dict` renders as an empty value / `# KEY=`. Whitespace-only defaults (`"   "`) still count as secret material and stay masked.

DSN types (`HttpUrl`, `PostgresDsn`, `RedisDsn`, including their `Optional` forms) are the exception on the runtime and error surfaces: `sensitive=True` adds no full-value masking to `repr(config)` or load-time error `value`/message. What applies there is the DSN type's own URL redaction — userinfo, invalid-port-position, query-string, and fragment credentials render as `***` — plus masked `value` (`SecretStr('**********')`) with the scheme/host diagnostic on a coercion error. That redaction does not cover a credential in the URL *path* (a webhook token such as `https://hooks.example.com/services/T00/B00/XXXXXXXX`) or a value that is not URL-shaped at all. Declare those as `SecretStr` (or a plain `str` with `sensitive=True`) instead. `describe()`, `generate_env_example()`, and `repr(FieldInfo)` do fully mask a `sensitive=True` DSN default (`<secret>`, `# KEY=your_secret_here`, `default=<secret>`), except that an exactly empty default (`""` — no credentials to hide) renders unmasked like any other empty default.

`sensitive` follows inheritance like any other `Field` parameter: a subclass that inherits the field keeps the masking, while redeclaring it with a fresh `Field(...)` resets `sensitive` to `False` unless you pass `sensitive=True` again.

A field is also sensitive by declaration when its type is `SecretStr`, a DSN type, an `Enum` or `Literal` whose members wrap `SecretStr` or DSN values, or any collection/nested generic holding one of them (`list[SecretStr]`, `set[PostgresDsn]`, `dict[str, SecretStr]`, `list[SecretStr] | None`, `list[CredEnum]`, …) — no `sensitive=True` needed. Those fields get the same masking on constraint, coercion, and hook errors and in `repr(config)`; a collection value is masked wholesale (`'**********'`) rather than element by element.

One declared type is deliberately outside automatic type-based masking: `Json[...]` inner types (for example, `Json[list[SecretStr]]`) are not inspected automatically, so declare `Field(sensitive=True)` on any JSON field that may hold secrets.

To feed a log scrubber or redaction filter, `config.iter_sensitive_values()` yields the plaintext secrets a loaded instance actually holds — `SecretStr` values, DSN passwords (and whole URLs for `sensitive=True` DSNs), and the strings of `sensitive=True` fields, including inside typed containers — see [Extracting Secret Values for Log Scrubbing](configuration-docs.md#extracting-secret-values-for-log-scrubbing). Pass `include_dsn_credentials=False` to keep DSN-typed fields out of the scrubber: the flag governs credential extraction from runtime `BaseDsn` instances, so only `SecretStr` and `sensitive=True` values (plus the whole URL of a `sensitive=True` DSN) are yielded.

### Nested Sections

Declaring `Field(sensitive=True)` on a nested `DotEnvConfig` section marks every leaf it owns, at any depth, instead of the section container alone. Sensitivity only ever accumulates downward: a leaf inside a sensitive section is sensitive even when its own declaration is not, and a descendant cannot opt out.

```python
class Credentials(DotEnvConfig):
    token: str = Field(min_length=32)


class AppConfig(DotEnvConfig):
    creds: Credentials = Field(default_factory=Credentials, sensitive=True)
    public_creds: Credentials = Field(default_factory=Credentials)
```

With that declaration:

- `load()`, `load_from_dict()`, `reload()`, `load_field()`, `load_field_with_source()`, `with_overrides()`, and a layered `load(overrides=...)` mask coercion, constraint, validator, `Path`, interpolated-default, `Json[...]`, and DSN errors on `creds` leaves, and detach the exception chain.
- `repr(app)` masks the section as a whole, `repr(app.creds)` masks every field of the child instance, and `app.creds.iter_sensitive_values()` yields the section's own secrets. `iter_sensitive_values(recursive=False)` stays local to the section's own leaves and does not descend into grandchildren.
- `iter_fields()`, `describe()`, `describe_fields()`, and `generate_env_example()` report or redact the same leaves, as described in [Inspecting the Schema Programmatically](configuration-docs.md#inspecting-the-schema-programmatically).

Sensitivity belongs to the mount, not to the class. The `public_creds` sibling above, a standalone `Credentials.load_from_dict(...)`, and `Credentials.iter_fields()` stay completely unmasked, and the shared class declaration is never modified. Reusing a section class keeps sibling mounts isolated, whereas assigning the same loaded instance into both public and sensitive mounts tightens sensitivity for every holder.

An extracted child instance keeps the secrecy of the mount it came from. `app.creds` stays masked on `repr()`, keeps yielding its secrets, and passes the sensitivity on through `reload()` and `with_overrides()`. Assigning it under a non-sensitive field of another config (`other.creds = app.creds`) keeps it masked there too, and the receiving config's `iter_sensitive_values()` yields its secrets. A child cannot lose the sensitivity it was loaded with, so derive a public copy by loading the section class directly rather than by clearing the flag. Note that `describe()`, `describe_fields()`, and `iter_fields()` are classmethods that reflect the class schema rather than an extracted instance's mount sensitivity.

An inactive optional sensitive section (`creds: Credentials | None = Field(default=None, sensitive=True)`) still masks the instance it resolves from `default=` or `default_factory=`. When `default_factory=Credentials` (the section class itself or a subclass) returns a fresh unloaded instance, the loader hydrates that instance directly with inherited sensitivity so constructor-created custom attributes and resources stay under single ownership. When `default=` is a section instance or `default_factory=` is any other callable (such as a `lambda`, `functools.partial`, or shared singleton helper), the inactive optional section returns a schema-only owned copy allocated without calling `__init__`: it copies declared fields, nested sections, and load provenance, omits custom attributes outside the schema, and leaves any shared instance untouched. (When the section activates from environment variables, it is constructed normally via `Credentials()`.) Because schema-only copies do not run `__init__` or retain custom attributes, a custom `__del__` on a section class used this way should guard attribute access (for example `getattr(self, "resource", None)`). Non-sensitive sections keep the exact behaviour they had, including returning a factory result as the same object.

!!! warning "Masking boundary"
    Masking is a display and error-path guarantee, not a container for secrets. `dict()` still returns the real value, `post_load()` values are not inspected, and traceback frame locals hold the plaintext. See [SECURITY.md](https://github.com/AZX-PBC-OSS/dotenvmodel/blob/main/SECURITY.md).

---

## Required Fields

There are three ways to mark a field as required. All produce identical runtime behavior on non-`Optional` fields and have no type checker issues. On an `Optional[T]` (or `T | None`) annotation, including optional nested sections, `Field(...)`, `Required`, and bare `...` keep the field explicitly required, whereas `Field()` with no arguments defaults to `None`. An explicitly required field cannot also declare a `default_factory`: combining `Field(...)` with `default_factory` raises `ValueError` when the field is declared.

=== "`Field(...)` — Recommended"

    Pydantic-style ellipsis syntax. This is the recommended approach because it's consistent with Pydantic's API and makes it explicit that you're defining a field.

    ```python
    from dotenvmodel import DotEnvConfig, Field


    class Config(DotEnvConfig):
        api_key: str = Field(...)
        database_url: str = Field(...)
    ```

=== "`Field()` — No default"

    `Field()` with no arguments also marks a field as required.

    ```python
    from dotenvmodel import DotEnvConfig, Field


    class Config(DotEnvConfig):
        database_url: str = Field()
        api_key: str = Field()
    ```

=== "`Required` sentinel"

    The `Required` sentinel is an explicit alternative when a field has no constraints or defaults.

    ```python
    from dotenvmodel import DotEnvConfig, Required


    class Config(DotEnvConfig):
        database_url: str = Required
        api_key: str = Required
    ```

!!! tip "Which should I use?"
    We recommend **`Field(...)`** — it's consistent with Pydantic's API and makes it visually obvious that you're defining a field with no default. Use `Required` if you prefer the more declarative syntax for fields without constraints.

---

## Defaults

=== "`default` — Immutable values"

    Use `default` for immutable values like `str`, `int`, `float`, `bool`, and `None`. Literal mutable defaults (`list`, `dict`, `set`) are safe too; each `load()` deep-copies them, so instances never share the same object. Literal defaults must be deep-copyable: a default holding state that `copy.deepcopy` cannot handle (a lock, a socket) raises `TypeError` at load time and from inspection (`get_fields()`, `iter_fields()`). Use `default_factory` for such values.

    ```python
    class Config(DotEnvConfig):
        port: int = Field(default=8000)
        debug: bool = Field(default=False)
        host: str = Field(default="0.0.0.0")
        timeout: float | None = Field(default=None)
        hosts: list[str] = Field(default=["localhost"])  # deep-copied per load
    ```

=== "`default_factory` — Mutable values, no copy cost"

    Prefer `default_factory` for mutable defaults: the factory is invoked on every load and its result is normally handed out as-is, avoiding a per-load deep copy. Construct new values inside the factory: a factory that returns a shared object keeps that object shared across loads. During default resolution, a scalar `Path` is finalized when its options apply, and a collection declared to hold `Path` elements is rebuilt while a path option is active, without mutating the factory's object. With every path option off, the value's identity is preserved. `Field()` raises a `ValueError` if you specify both `default` and `default_factory`, including the explicit-ellipsis spelling `Field(...)`. A non-callable `default_factory` raises `TypeError` at declaration.

    ```python
    class Config(DotEnvConfig):
        hosts: list[str] = Field(default_factory=list)
        tags: dict[str, str] = Field(default_factory=dict)
        roles: set[str] = Field(default_factory=set)
    ```

!!! note "Mutable literal defaults are copied, not shared"
    `Field(default=[...])` hands every `load()` an independent deep copy (pydantic-style `smart_deepcopy`), so mutating one instance's value cannot leak into other instances or future loads. Immutable defaults are returned as-is at zero cost. `default_factory` remains the idiomatic choice for mutable defaults because it skips the deep copy; the Path finalization described above still applies.

!!! note "`str` defaults are coerced and validated for non-`str` field types"
    A `str` default for a non-`str` field type is coerced to the declared type and run through validation at load — e.g. a `bool` default of `'false'` becomes `False`, a `SecretStr` default becomes a masked `SecretStr`, and a `PostgresDsn` default is validated (a bad scheme raises at load) with its password redacted in `repr`. Non-`str` defaults (e.g. `int 8000`, `default_factory=list`) and `str` defaults for `str`-typed fields are left untouched.

    An empty `str` default (`""`, a `default_factory` returning `""`, or a `${VAR}` reference resolving to `""`) follows the ordinary empty-string coercion rules. If coercion produces `None`, an `Optional[T]` field loads `None`, while a non-`Optional` field raises `TypeCoercionError` rather than silently loading `None` and skipping validation. Other non-`None` results, such as `False` for `bool`, an empty collection, or a declared empty `Literal`/enum member, load normally.

!!! note "`str` defaults are interpolation templates"
    `${VAR}` and `${VAR:-default}` references in a `str` default resolve at load time against the fully merged `.env` cascade over the process environment — every merged key is visible to every reference, unlike `.env` values themselves, which resolve progressively in merged-key order. `default_factory` results are never interpolated, and resolution re-runs on every `load()` / `reload()`. See [Variable Interpolation](loading.md#variable-interpolation) for the full semantics.

---

## Aliases

Use `alias` to read from a different environment variable name than the field name. When `alias` is set, `env_prefix` is **not** applied — the alias is absolute.

```python
class Config(DotEnvConfig):
    env_prefix = "APP_"

    # Field name: postgres_dsn
    # Reads from: DATABASE_URL (alias is absolute, no prefix applied)
    postgres_dsn: str = Field(alias="DATABASE_URL")

    # Field name: api_token
    # Reads from: SECRET_TOKEN (alias is absolute)
    api_token: str = Field(alias="SECRET_TOKEN")

    # Field name: name
    # Reads from: APP_NAME (prefix applied, no alias)
    name: str = Field()
```

!!! note "Aliases override prefixes"
    When you set an `alias`, the `env_prefix` on the class is **not** applied to that field. See the [Environment Prefixes guide](prefixes.md) for full details on prefix and alias interaction.

### Fallback aliases

Pass an ordered sequence to read a renamed variable without downtime: the field resolves the first name that is present, in declaration order, and falls back to the next one when it is unset.

```python
class Config(DotEnvConfig):
    # Reads NEW_API_KEY first, then OLD_API_KEY.
    api_key: str = Field(alias=["NEW_API_KEY", "OLD_API_KEY"])
```

Lookup is source-layer first, then alias order. Under the default `override=False`, the process environment wins across *every* alias before the `.env` layer is consulted, so a committed `.env` value for `OLD_API_KEY` never silently overrides a production `NEW_API_KEY`. With `override=True`, the `.env` layer wins across every alias instead. Within one layer, an explicit empty value (`NEW_API_KEY=`) counts as present and stops the search, just like any other present key.

Errors and `ValidatorContext.env_var_name` name the alias that actually supplied the value. A `MissingFieldError` reports the primary (first) name and lists the fallback aliases in its hint. `describe()` and generated `.env.example` files keep the primary name in the `env_var` column and document the fallbacks in the constraints comment. Use [`get_env_var_names()`][dotenvmodel.loading.get_env_var_names] to compute the full ordered list.

An alias list must be an ordered `Sequence[str]` — a list or tuple. Empty sequences, `bytes`/`bytearray`, unordered sets, blank or non-`str` entries, and duplicate names are rejected at `Field()` construction.

---

## Descriptions

Add a `description` to document your fields. Descriptions appear in `describe()` output and generated `.env.example` files, making them valuable for team documentation and onboarding.

```python
class Config(DotEnvConfig):
    timeout: float = Field(
        default=30.0,
        ge=0.1,
        description="API request timeout in seconds",
    )
    port: int = Field(
        default=8000,
        ge=1,
        le=65535,
        description="Server port number",
    )
    database_password: SecretStr = Field(
        default=SecretStr("change_me_in_production"),
        min_length=8,
        description="Database connection password",
    )
```

See the [Configuration Documentation guide](configuration-docs.md) for examples of how descriptions appear in generated output.

---

## Example Placeholders

`example` declares a public placeholder for a field — a realistic URL shape, key format, or token template — without supplying a default. It flows into generated `.env.example` files and into the `Example` column of the table, markdown, and HTML documentation formats, and into the JSON output as an `"example"` key.

```python
class Config(DotEnvConfig):
    api_url: str = Field(example="https://api.example.com/v1")
    api_key: SecretStr = Field(
        default=SecretStr("change_me_in_production"),
        example="sk-your-key-here",
    )
    region: str = Field(default="us-east-1", example="eu-west-1")
```

An example is always documentation, never data: it is written on a comment line, so it cannot pre-fill a required variable's active `VAR=` line. On a sensitive field whose default is masked, the declared example replaces the generic `your_secret_here` placeholder. Omitting `example` keeps the previous output exactly, and a config where no field declares one renders without an `Example` column at all.

An example is validated when the field is declared: it must be a `str` or `None` (a `TypeError` otherwise), the empty string is allowed, and control characters, DEL, the C1 block, and the Unicode line/paragraph separators are rejected with a `ValueError` that does not echo the rejected text. That keeps an example from splitting the generated line it is written to.

Truncation never applies to an example: `describe(truncate=True)` bounds long descriptions, defaults, and constraints, while only the ASCII table's fixed-width column caps what it shows, and `truncate=False` removes even that cap.

See [Configuration Documentation](configuration-docs.md#examples-and-placeholders) for how each output format renders an example.

---

## Field Metadata

`metadata` attaches arbitrary, read-only tags to a field for programmatic consumers
— ownership, classification, or the team that rotates a credential. It has no
effect on loading or validation, and it is deliberately absent from every rendered
surface (`describe()`, `.env.example`, `repr(FieldInfo)`, and `repr(FieldSpec)`), so
metadata never leaks into generated docs or logs.

```python
class Config(DotEnvConfig):
    database_password: SecretStr = Field(metadata={"owner": "platform", "classification": "secret"})


field_type, field_info = Config.get_fields()["database_password"]
field_info.metadata["owner"]  # "platform"
```

Keys must be `str` (a non-`str` key raises `TypeError`, as does a value that is not a
`Mapping`). The mapping is snapshotted into an immutable `MappingProxyType` when the
field is declared, and nested built-in containers inside its values are copied, so
mutating the dict or nested containers you passed later cannot change the field.
Opaque values (for example locks, modules, or custom objects) and callables are
stored as shared references and must be treated as read-only. Metadata follows
normal field inheritance: an inherited field keeps it, while redeclaring the field
with a fresh `Field(...)` replaces it (it is not merged with the base declaration).

Inspection results are isolated snapshots. `get_fields()` returns a fresh
dictionary with a distinct `FieldInfo` per field, and each `FieldSpec.field_info`
from `iter_fields()` is an equally isolated snapshot whose policy options are
resolved for its section. Built-in containers (the literal default, `choices`,
nested containers inside metadata values, and validator-hook lists) are copied;
literal defaults follow the existing deep-copy contract, so an uncopyable literal
default raises `TypeError`. Opaque metadata values, opaque choice entries, and
validator callables are shared references and must be treated as read-only;
mutating a shared opaque object can still affect matching, rendering, or loading
where it is read. Mutating a copied snapshot container or snapshot attribute
cannot change the class schema, loading, redaction, `describe()`, or generated
`.env.example`; runtime configuration belongs in `Field(...)` declarations, not
in mutation of an inspection result.

---

## String Stripping

The `strip` parameter cleans raw string values **before** coercion and validation. It applies to string-like fields: `str`, `SecretStr`, their `Optional` forms, `str` subclasses (`HttpUrl`, `PostgresDsn`, `RedisDsn`), and `Literal["a", "b"]` fields whose every member is `str`. It also applies to `date` and `date | None` fields, where padding is removed before ISO-8601 parsing.

```python
import re


class Config(DotEnvConfig):
    # Whitespace strip: "  hello  " -> "hello"
    name: str = Field(strip=True)

    # Char-set strip (str.strip(chars) semantics): ",'hello'," -> "hello"
    tag: str = Field(strip=",'\"")

    # Regex strip: removes every match, anywhere in the string
    key: SecretStr = Field(strip=re.compile(r"^['\"]+|['\"]+$"))
```

Set the `strip_strings` class attribute to strip every string-like or `date` field by default; per-field `strip` overrides it:

```python
class Config(DotEnvConfig):
    strip_strings = True

    name: str = Field()  # stripped (inherits class setting)
    literal: str = Field(strip=False)  # per-field override wins
```

A nested config section inherits the enclosing section's `strip_strings` unless the nested class — or a base or mixin between it and `DotEnvConfig` — declares its own, so the setting reaches the whole subtree except where a descendant overrides it. A per-field `strip` still wins over both. Calling `Section.describe()` directly uses standalone section policies, whereas `Root.describe()` applies the policies inherited from enclosing sections.

!!! note "A declared `Literal`/`Enum` member is taken verbatim"
    Member matching outranks stripping for string-like types (`str`, `StrEnum`, and all-`str` `Literal[...]`): when the raw value already matches one of the field's declared `Literal` members, or a `StrEnum` member's value or name, it loads as that member and is not stripped. A whitespace-bearing member such as `Literal["   ", "fast"]` (or a padded `StrEnum` value) therefore stays reachable under `strip_strings = True`. Every other value for those string-like types is still stripped first, so `Literal["dev", "prod"]` and `StrEnum` keep accepting `"  dev  "`. Plain `Enum` and mixed `Literal` annotations (such as `Literal["a", 1]`) are not string-like and are never stripped first — a plain string-valued `Enum` rejects `" fast "` and `Literal["a", 1]` rejects `" a "`. Non-string integer `Literal` members parse with Python's `int(value.strip())` (accepting spellings such as `"1_0"` and `"+1"`), so on `Literal[1, "1"]` unpadded `"1"` loads `"1"` while padded `" 1 "` loads `1`.

!!! note "Stripping is processing, not validation"
    `strip` runs even with `validate=False`, and constraints see the stripped value — `min_length` checks the final length, and a whitespace-only value for an `Optional[str]` field strips to `""`, which maps to `None`.

!!! note "Strip runs before URL-unquoting on `SecretStr`"
    For `SecretStr` fields, `strip` is applied to the raw value **before** `url_unquote`. With `strip=True`, only literal whitespace is removed, so percent-encoded whitespace such as `%20` survives unchanged and is decoded to a space afterwards; a trailing `%20` therefore leaves a trailing space in the loaded secret. Use a `re.Pattern` strip matching the percent-encoded form if you need to remove it before decoding.

!!! warning "Use linear-time regex patterns"
    Both the `regex` constraint and `strip` with an `re.Pattern` run developer-supplied patterns against env values, which can be operator-controlled. Avoid patterns with nested quantifiers (e.g. `(a+)+`, `(a*)*`) that can cause catastrophic backtracking (ReDoS). Prefer anchored, linear-time patterns.

---

## Secret Value Fidelity

Two options disable dotenvmodel's transformations for opaque secrets. Both are tri-state: `None` (the default) inherits the class-level setting, `True` / `False` pin the field.

| Option | Class setting | Default | Effect |
|---|---|---|---|
| `url_unquote` | `url_unquote_secrets` | `True` | URL-decode `SecretStr` raw values (`urllib.parse.unquote`). |
| `interpolate` | `interpolate_values` | `True` | Resolve `${VAR}` / `${VAR:-default}` references in dotfile values and in the field's own literal string default. |

```python
class Config(DotEnvConfig):
    # Class-wide: secrets are opaque, so do not URL-decode them
    url_unquote_secrets = False

    # "p%40ss" stays percent-encoded
    api_key: SecretStr = Field()

    # ... except this one, whose provider really does encode it
    encoded_key: SecretStr = Field(url_unquote=True)

    # A token containing "${...}" text survives untouched
    signing_key: SecretStr = Field(interpolate=False)
```

Both settings resolve at load time against the class actually being loaded: a subclass inherits them normally, and a nested config section inherits the enclosing section's values unless it declares its own — the same rule [String Stripping](#string-stripping) follows. A per-field pin still wins over both.

!!! note "Scope: parsed values and independent stripping"
    These opt-outs suppress only URL-unquoting and `${VAR}` interpolation; fidelity starts from `python-dotenv`'s parsed value. Quotes, escape sequences, `export` prefixes, and inline comments are still processed by `python-dotenv` when reading `.env` files, so quote values where dotenv syntax would otherwise consume comments or escapes (for example, `'pass #word'` or `'a\nb'`). [String Stripping](#string-stripping) also remains independent — set `Field(strip=False)` when leading or trailing whitespace is significant, including when `strip_strings = True` is enabled on the class.

!!! note "Interpolation opt-out covers both template paths"
    `interpolate=False` suppresses `${VAR}` resolution in the field's `.env` value **and** in its literal string default. It does not change where a value comes from: process-environment values, `load_from_dict()` values, and `default_factory` results are never interpolated in either mode. See [Variable Interpolation](loading.md#variable-interpolation).

!!! note "URL-unquoting follows the value into collections"
    `list[SecretStr]`, `set[SecretStr]`, `tuple[SecretStr, ...]`, and `dict[str, SecretStr]` elements all use the effective `url_unquote` setting — field-level or class-level.

---

## Numeric Finiteness

`float` and `Decimal` fields accept `NaN`, `+inf`, and `-inf` by default. Set `allow_non_finite = False` on the class to reject them, or override per field with the tri-state `finite` option:

```python
from decimal import Decimal

from dotenvmodel import DotEnvConfig, Field


class Config(DotEnvConfig):
    allow_non_finite = False

    ratio: float = Field(default=1.0)  # inherits the strict class policy
    raw_metric: float = Field(default=1.0, finite=False)  # unbounded opt-out
    budget: Decimal = Field(default=Decimal("0"))  # rejects NaN, sNaN, and ±inf
```

A rejected value raises `ConstraintViolationError` with `Constraint: finite`; `None` on an `Optional[float]`/`Optional[Decimal]` field still passes. A bounded numeric field always requires a finite value and rejects `finite=False` at `Field()` construction. A nested config section inherits `allow_non_finite` from its enclosing section unless it declares its own, the same rule [String Stripping](#string-stripping) and [Secret Value Fidelity](#secret-value-fidelity) follow. The full runtime and declaration rules are in the [Validation guide](validation.md#non-finite-numbers).

---

## Case-Insensitive Matching

`Field(case_sensitive=False)` matches plain-string inputs against `choices` and `Literal[...]` members with `str.casefold()`, then returns the declared spelling. It suits values operators type by hand or by template — log levels, environment names, feature flags — without losing the canonical spelling your code compares against. `describe()` and generated `.env.example` comments render it as `case_insensitive` in the constraints.

```python
from typing import Literal

from dotenvmodel import DotEnvConfig, Field


class Config(DotEnvConfig):
    log_level: Literal["DEBUG", "INFO", "WARNING"] = Field(default="INFO", case_sensitive=False)
    environment: str = Field(
        default="dev", choices=["dev", "staging", "prod"], case_sensitive=False
    )


config = Config.load_from_dict({"LOG_LEVEL": "debug", "ENVIRONMENT": "PROD"})
config.log_level  # 'DEBUG' — the declared Literal member
config.environment  # 'prod' — the declared choice
```

Normalization is part of loading, not validation: `load_from_dict(..., validate=False)` returns the same canonical value for a matching input, while a non-matching input is simply not normalized. `str.casefold()` is the Unicode case-insensitive comparison, so `"STRASSE"` matches `"Straße"`.

```python
config = Config.load_from_dict({"ENVIRONMENT": "qa"}, validate=False)
config.environment  # 'qa' — no choice matched, so nothing to normalize
```

A non-matching `Literal` value still raises `TypeCoercionError`: `validate=False` skips constraint validation, not type coercion.

!!! warning "Declarations fail fast"
    `case_sensitive=False` is rejected at declaration time where it cannot apply or would be ambiguous:

    - on `SecretStr`, `BaseDsn` types, and `Enum` fields (their existing matching and identity semantics stay unchanged),
    - on fields with no plain-string member to match (for example a plain `str` field without `choices`, an `int` field, or `Literal[1, 2]`),
    - on member lists with a `casefold()` collision — `choices=["Dev", "dev"]` at `Field()` construction and `Literal["Dev", "dev"]` at class definition — because the canonical spelling would depend on declaration order.

    Colliding values are redacted when the field is `sensitive=True`, so a declaration-time error never leaks a secret.

!!! note "Mixed Literals keep their non-string members"
    `Literal[1, "auto"]` matches `"AUTO"` to `"auto"` while `"1"` still matches the `int` member `1`. A `Literal[...]` and `choices` on the same field both apply: the `Literal` member is canonicalized first, then `choices` validates the result case-insensitively without replacing its declared `Literal` spelling.

---

## Path Options

Five parameters control `Path` field behavior:

```python
from pathlib import Path


class Config(DotEnvConfig):
    # Resolved by default (expanduser + resolve)
    # ~/logs becomes /home/user/logs
    # ./output becomes /cwd/output
    log_dir: Path = Field(default=Path("/var/log/app"))

    # Keep paths raw (no resolution)
    raw_path: Path = Field(resolve_path=False)

    # Require the path to exist
    config_file: Path = Field(require_exists=True)

    # Require a regular file: directories, missing paths, and broken
    # symlinks are rejected
    certificate: Path = Field(require_file=True)

    # Require a directory: files and missing paths are rejected
    data_dir: Path = Field(require_dir=True)

    # Anchor relative values to the load's env_dir instead of the cwd
    cache_dir: Path = Field(resolve_relative_to="env_dir")
```

`resolve_relative_to="env_dir"` is for applications that load configuration
from another directory: `./output` then means `<env_dir>/output` rather than
`<cwd>/output`. Absolute and `~/` values are unaffected, a load with no `env_dir`
context such as `load_from_dict()` falls back to the working directory, and the
option requires `resolve_path=True`. See
[Relative `Path` Values and `env_dir`](loading.md#relative-path-values-and-env_dir)
for the surfaces it applies to.

`require_file` and `require_dir` imply `require_exists`, accept symlinks that
point at the required kind, and cannot be combined with each other. They apply
to every `Path` element of a collection too:

```python
class Config(DotEnvConfig):
    certificates: list[Path] = Field(default_factory=list, require_file=True)
    # CERTIFICATES=/etc/ssl/a.pem,/etc/ssl/b.pem
```

A typed `Path` default inside a collection is finalized like any other value,
with the source container rebuilt rather than mutated, so a literal or
factory default never changes between loads. Non-`Path` leaves and mismatched
runtime container shapes inside collection defaults pass through unchanged:

```python
class Config(DotEnvConfig):
    log_dirs: list[Path] = Field(default=[Path("~/logs")])
    # config.log_dirs == [(Path.home() / "logs").resolve()]
```

The checks run on every surface, including `validate=False`. Declaring
`require_file`, `require_dir`, or `resolve_relative_to="env_dir"` on an
unsupported annotation (for example `str`, a bare `list`, or a `Path | str`
union) raises `TypeError` when the class is defined, because the option could
never apply. `resolve_path` and `require_exists` predate that check and stay
declaration-compatible on any type. See
[Path Checks](validation.md#path-checks) for the failure rules.

---

## Class Attributes (`ClassVar`) and Annotation Resolution

Use `ClassVar` or `ClassVar[T]` (including qualified `typing.ClassVar`, runtime aliases, `Annotated`/`Final`-wrapped forms, and PEP 563 string annotations) to declare class-level state that is **not** an environment-backed field:

```python
from typing import ClassVar

from dotenvmodel import DotEnvConfig, Field


class Config(DotEnvConfig):
    VERSION: ClassVar[str] = "2.0"
    port: int = Field(default=8000)
```

A `ClassVar` declaration behaves as ordinary Python class state:

- Keeps its class attribute value intact on the class (unlike plain annotated attributes, which become config fields with `None` placeholders on the class).
- Is excluded from `get_fields()`, `describe()`, and `generate_env_example()`.
- Is treated as unknown under `extra_policy` if a same-named environment variable is present.
- Cannot be targeted by `@field_validator` (the metaclass rejects it as an unknown field).
- Removes an inherited config field when a subclass redeclares that name as `ClassVar`.
- Never evaluates its inner type argument at runtime, so `ClassVar[TypeCheckingOnly]` succeeds even when `TypeCheckingOnly` is only imported under `if TYPE_CHECKING:`.

### Overriding the Built-in Class-Level Knobs

`DotEnvConfig` declares its own knobs — `env_prefix`, `strip_strings`, `url_unquote_secrets`, `interpolate_values`, `allow_non_finite`, `env_selector_var`, `extra_policy`, `extra_policy_scope`, `extra_ignored_vars`, `extra_ignored_prefixes`, and `cached_ttl` — as `ClassVar[...]`. Override one with an unannotated assignment or a matching `ClassVar[...]` annotation:

```python
from typing import ClassVar, Literal

from dotenvmodel import DotEnvConfig


class Config(DotEnvConfig):
    env_prefix = "APP_"
    extra_policy: ClassVar[Literal["ignore", "warn", "forbid"]] = "forbid"
    extra_policy_scope: ClassVar[Literal["all", "dotenv"]] = "dotenv"
```

The instance-attribute spelling (`env_prefix: str = "APP_"`) still loads at runtime, but static type checkers reject it as an instance variable overriding a class variable. Use one of the two forms above so the override stays type-checked.

These built-in knob names are reserved as class settings and cannot be declared as environment-backed fields: an annotation-only declaration without `ClassVar[...]` or a `Field()`/`Required`/`...` declaration on any of them raises `TypeError` at class definition. If you need an environment variable with the same name (for example `CACHED_TTL`), declare a differently named field and map it with `Field(alias="CACHED_TTL")`.

### Forward-Reference Annotation Resolution

Forward-reference annotations on real config fields — whether from `from __future__ import annotations` (PEP 563), explicitly quoted strings, or Python 3.14+ lazy annotations — are resolved per field at class-definition time against the defining module's globals, the enclosing function's locals (for locally defined classes), and class-body definitions (such as nested `Enum`s or inner classes).

If a real field's annotation refers to a `TYPE_CHECKING`-only or undefined name, class creation fails fast with a chained `TypeError` naming `ClassName.field_name` instead of deferring the error until `load()`.

---

## See Also

- [Supported Types](types.md) — all types you can use with `Field()`
- [Validation](validation.md) — detailed constraint reference
- [Environment Prefixes](prefixes.md) — how `env_prefix` interacts with `alias`
- [Fields API](../api-reference/fields.md) — auto-generated API reference, including [`FieldSpec`][dotenvmodel._schema.FieldSpec]
