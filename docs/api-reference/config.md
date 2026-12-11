# DotEnvConfig

The `DotEnvConfig` class is the base class for all configuration definitions. Subclass it to define your configuration schema using type annotations and `Field()` descriptors.

Besides rendering with `describe()` and `generate_env_example()`, the class exposes
its schema as data through the `iter_fields()`, `env_var_names()`, and
`env_prefixes()` classmethods, and an instance exposes the plaintext secrets it
holds through `iter_sensitive_values()`.

Each instance also reports its load state through the read-only `is_loaded`
boolean, its leaf-local `field_sources` mapping (each direct field's
[`FieldSource`][dotenvmodel.config.FieldSource]), and `fields_set` — the leaf
fields an external source supplied. The three are visible inside `post_load()`,
are committed atomically by `reload()`, and survive pickle round trips whenever
the instance's field values are otherwise picklable.

`with_overrides()` derives an independent copy of a loaded instance with only
the named fields changed, keeping untouched values and provenance and running
`post_load()` on the copy.

`load(overrides=...)` and `reload(overrides=...)` layer a partial programmatic
override tree above the environment/dotfile cascade and the field defaults,
validating its shape before any dotfile is read. The applied tree is recorded
privately and replayed by a bare `reload()`; `reload(overrides={})` clears it.

`load_field()` resolves one leaf field — a top-level name such as `"port"` or an
exact dotted path such as `"db.port"` — through the same cascade, section
policies, coercion, constraints, and validators as `load()`, without resolving
any other field, running `extra_policy`, or running `post_load()`. The path is
checked against the schema before any dotfile is read.

`load_field()` also accepts `params=` (a resolved `LoadParams` record such as
`config.loaded_with()`) and `dotenv_layer=` (an already-read `DotenvLayer` from
`read_env_files(params=params)`), so several single-field lookups can reuse one
resolved snapshot and one cascade read. An explicit keyword still wins over the
record, a supplied layer wins over a recorded or ambient `read_dotfiles=False`,
and `params=config.loaded_with()` never replays the overrides a load adopted.

`load_field_with_source()` takes the same keyword arguments and returns
`(value, source)`, where `source` is the [`FieldSource`][dotenvmodel.config.FieldSource]
that supplied the value: `"environ"`, `"dotenv"`, or `"default"` — matching
what `load()` records in `field_sources` for that leaf. Both methods accept
`require_explicit=True` to raise `MissingFieldError` rather than return a value
whose source would be `"default"`; the check runs before `default_factory`, a
`${VAR}` default template, or default validation, and stays active with
`validate=False`. A blank `""` that is itself the configured value for an
`Optional[T]`, `str`, collection, or declared blank `Literal`/`Enum` member
still counts as explicit, so the rule succeeds exactly when a full `load()`
would count the field in `fields_set`. Path errors raised by
`load_field_with_source()` name that method.

::: dotenvmodel.config
