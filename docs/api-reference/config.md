# DotEnvConfig

The `DotEnvConfig` class is the base class for all configuration definitions. Subclass it to define your configuration schema using type annotations and `Field()` descriptors.

Besides rendering with `describe()` and `generate_env_example()`, the class exposes
its schema as data through the `describe_fields()`, `iter_fields()`,
`env_var_names()`, and `env_prefixes()` classmethods, and an instance exposes the
plaintext secrets it holds through `iter_sensitive_values()`. Pass
`include_dsn_credentials=False` to skip credential extraction from runtime
`BaseDsn` instances; a `sensitive=True` DSN then yields only its whole URL.

`describe_fields()` returns the formatted, redacted `FieldDescription` rows
`describe()` renders for the same options; `iter_fields()` returns raw typed
`FieldSpec` leaves carrying a resolved `FieldInfo` snapshot (with section
policies and any enclosing sensitive mount applied) for tooling that needs the
structured field metadata.

Sensitivity declared on a nested section container applies to every leaf below
it. A leaf inside a `Field(sensitive=True)` section masks its value on load,
reload, and override errors, in `repr()`, and on the schema surfaces above, at
any depth. Its plaintext is included in `iter_sensitive_values()` for log
scrubbing. A section instance extracted from such a mount (`config.creds`)
keeps that sensitivity: it masks its own `repr()`, yields its own secrets, and
carries the sensitivity through `reload()` and `with_overrides()`, including
after it is assigned under a non-sensitive field of another config. The same
section class mounted publicly elsewhere, or used on its own, stays unmasked.

Each instance also reports its load state through the read-only `is_loaded`
boolean, its leaf-local `field_sources` mapping (each direct field's
[`FieldSource`][dotenvmodel.config.FieldSource]), `field_env_vars` (the exact
environment variable name that supplied each field, or `None` when no variable
did), and `fields_set`, the leaf fields an external source supplied. The four
are visible inside `post_load()`, which can also read the load in progress
through `loaded_with()`. They are committed atomically by `reload()` and
survive pickle round trips whenever the instance's field values are otherwise
picklable. `field_env_vars` reports the alias that actually supplied each value
on this instance; the aliases a leaf field is declared to read are the schema's,
reported by `FieldDescription.env_vars` on a recursive `describe_fields()` row
(or `FieldSpec.env_vars` from `iter_fields()`).

`with_overrides()` derives an independent copy of a loaded instance with only
the named fields changed, keeping untouched values and provenance and running
`post_load()` on the copy. A single invalid override raises its specific
`ValidationError` subclass, several are raised together as
`MultipleValidationErrors`, and a structural mapping or pre-existing target
mistake fails fast as `TypeError` or `ValueError` before the copy is built.

`load(overrides=...)` and `reload(overrides=...)` layer a partial programmatic
override tree above the environment/dotfile cascade and the field defaults,
validating its shape before any dotfile is read. The applied tree is recorded
privately and replayed by a bare `reload()`; `reload(overrides={})` clears it.

`load_field()` resolves one leaf field — a top-level name such as `"port"` or an
exact dotted path such as `"db.port"` — through the same cascade, section
policies, coercion, constraints, and validators as `load()`, without resolving
any other field, running `extra_policy`, or running `post_load()`. The path is
checked against the schema before any dotfile is read.

`load_field()` also accepts `params=` (a resolved `LoadParams` record — either
`config.loaded_with()` or `resolve_load_params(..., env_selector_var=Config.env_selector_var)`),
`dotenv_layer=` (the `DotenvLayer` produced by passing that same `params`
into `read_env_files(params=params)`), and `environ=` (a `Mapping[str, str]`
to read instead of `os.environ`), so several single-field lookups can reuse
one resolved snapshot and one cascade read, or resolve hermetically. A supplied
layer is consumed verbatim: later lookup knobs (`read_environ`, `load_local`,
etc.) never re-read the cascade or rewrite/undo interpolation on an
already-read `DotenvLayer`. An explicit keyword still wins over the record, a
supplied layer wins over a recorded or ambient `read_dotfiles=False`, and
`params=config.loaded_with()` never replays the overrides a load adopted.

`environ=` is the `${VAR}` base for dotfile values and literal string defaults
as well as the field's own lookup, so no process-environment value can reach the
result through those value sources. It wins over a recorded or ambient
`read_environ=False`, an empty mapping is still an explicit source that never
falls back to `os.environ`, and
pairing it with an explicit `read_environ=False` raises `ValueError`. Lookup and
interpolation stay exact-case on every platform, and a supplied `dotenv_layer=`
is never re-interpolated. The load-control knobs (`ENV`,
`env_selector_var`, `DOTENV_DIR`, `DOTENV_OVERRIDE`, `DOTENV_READ_DOTFILES`,
`DOTENV_LOAD_LOCAL`) still resolve through the process environment — except
when the mapping is paired with an explicit `read_dotfiles=False` and no
`params` record: that lookup is fully hermetic already, consulting no control
knob, with unset arguments taking their documented defaults. Outside that
shape, pass explicit knobs or a resolved `params` record to make a lookup
fully hermetic.

`load_field_with_source()` takes the same keyword arguments and returns
`(value, source)`, where `source` is the [`FieldSource`][dotenvmodel.config.FieldSource]
that supplied the value: `"environ"` (the process environment or an explicit
`environ=` mapping), `"dotenv"`, or `"default"` — matching
what `load()` records in `field_sources` for an active leaf without overrides.
Both methods accept `require_explicit=True` to guarantee the returned value does
not come from the field's own default, raising `MissingFieldError` whenever
`source` would be `"default"`; the check runs before `default_factory`, a
`${VAR}` default template, or default validation, and stays active with
`validate=False`. A blank `""` that is itself the configured value for an
`Optional[T]`, `str`, collection, or declared blank `Literal`/`Enum` member
still counts as explicit. For an active leaf without overrides this matches
`load()`'s `fields_set`, with two deliberate exceptions: single-field lookup is
leaf-only and skips optional-section activation (so a leaf inside an inactive or
required optional section can pass even when `load()` leaves the section `None`
or raises `MissingFieldError`), and `params=config.loaded_with()` never replays
recorded `load(overrides=...)` entries that `fields_set` counts on the loaded
instance. Path errors raised by `load_field_with_source()` name that method.

The `cached()` singleton's lifetime is governed by the class-level `cached_ttl`
setting: `None` (the default) never expires, while a `timedelta` or a positive
number of seconds bounds it, after which the next `cached()` call refreshes the
instance. `is_cached()` and `peek_cached()` treat an expired entry as cold
without triggering that load, and `cached_override()` never expires while its
block is active.

::: dotenvmodel.config
